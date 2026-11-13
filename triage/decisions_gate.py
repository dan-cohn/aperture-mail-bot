"""
Archive gate — a cheap second opinion before mail is filed away unseen.

WHY THIS EXISTS. Every misclassification that actually cost something has been a
FALSE ARCHIVE: a property-tax invoice, a relayed Nextdoor DM, a reply on a thread
already classified as an alert. Those emails were marked read and pulled out of
the inbox, so the only way to notice was to go looking. The opposite error — an
email left visible that did not need to be — costs a glance.

Categories 8, 10 and 11 are 52% of volume (measured over 708 emails, 2026-11-12),
so re-asking the main model about all of them would roughly double triage spend
for the inbox's least interesting half. Gemini's Decisions API is the right shape
for the job instead: it scores a fixed set of yes/no questions in one prefill
pass, generates NO output tokens, and returns a calibrated probability per
question rather than prose to parse. Measured: 185ms p50 and ~630 input tokens
per email, about $0.06 per thousand — roughly 1/30th the cost of a second
generateContent call, and fast enough to sit in the synchronous path.

WHAT IT IS NOT. It is not a classifier and does not replace triage. Asked to pick
one of the 12 categories cold, gemini-decision-1 reproduced the main model's
label 58% of the time against the main model's own 83% on identical inputs — it
cannot see the 18k-character prompt, since the Decisions API has no
system_instruction. So it is only ever asked narrow, self-contained questions
whose answers do not depend on Aperture's category rules, and it may only ever
make mail MORE visible, never less.

FAIL-OPEN, DELIBERATELY. Any error, timeout, or missing API key leaves the
original classification untouched. The gate is an improvement on the archive
path, not a dependency of it: an outage here must not stop mail being triaged.
Controlled by DECISIONS_GATE_ENABLED (default off), so it can be turned off on a
running service with one `gcloud run services update --update-env-vars`.
"""
import json
import logging
import ssl
import time
import urllib.error
import urllib.request

import certifi

from config import settings
from triage.schemas import TriageResult, outranks

logger = logging.getLogger(__name__)

_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"

# Only these actions are gated. ALERT and SUMMARY mail is already visible, so a
# second opinion could only make it louder — not a trade worth paying for.
_GATED_ACTIONS = ("ARCHIVE", "UNSUBSCRIBE")

# Each question names the category to promote to when it fires. The promotion is
# a floor, not an override: it is applied through `outranks`, so a question can
# only ever raise visibility. Categories come from triage/schemas.py — cat 2 is
# ALERT (a person is waiting on the user), cat 9 is INBOX (stays visible, silent).
#
# Keep these SELF-CONTAINED. The model cannot see Aperture's prompt, so a question
# like "is this category 10?" is unanswerable; "does this ask the user to pay
# money they owe?" is a fact about the email and answerable cold.
_QUESTIONS: dict[str, dict] = {
    "has_amount_due": {
        "promote_to": 2,
        "question": {
            "type": "noul",
            "instructions": (
                "Does this email ask the recipient to pay money they currently owe, "
                "or notify them of an outstanding balance or upcoming payment deadline?"
            ),
            "criteria": {
                "true_description": (
                    "An invoice, bill, statement with a balance due, payment reminder, "
                    "or past-due notice naming an amount the recipient still owes."
                ),
                "false_description": (
                    "A receipt, order confirmation, shipping notice, payment-received "
                    "confirmation, donation appeal, or marketing offer. Anything already "
                    "paid, or that merely mentions a price, is false. An AUTOPAY or "
                    "scheduled-payment notice is false — the money moves on its own and "
                    "the recipient need do nothing. Only money the recipient must act to "
                    "pay counts as true."
                ),
            },
        },
    },
    "is_relayed_dm": {
        "promote_to": 2,
        "question": {
            "type": "noul",
            "instructions": (
                "Is this a notification that one named individual sent the recipient a "
                "private one-to-one message on a platform, expecting a reply?"
            ),
            "criteria": {
                "true_description": (
                    "A platform relaying a person-to-person message, e.g. 'Shirley just "
                    "messaged you about…' from Nextdoor, LinkedIn, Facebook or similar."
                ),
                "false_description": (
                    "A feed post, comment, reaction, 'someone viewed your profile', "
                    "connection or friend INVITATION, group announcement, roll-up of "
                    "several people's activity, or any digest. A bare invitation with no "
                    "message is false."
                ),
            },
        },
    },
    "awaits_reply": {
        "promote_to": 9,
        "question": {
            "type": "noul",
            "instructions": (
                "Is a real human being waiting on the recipient to answer, decide, or act "
                "by a specific time, such that silence would have a consequence?"
            ),
            "criteria": {
                "true_description": (
                    "A person asks a direct question, requests a decision or document, "
                    "proposes a time to confirm, or names a deadline the recipient must meet."
                ),
                "false_description": (
                    "Automated mail, newsletters, marketing, receipts, notifications, or "
                    "anything a machine sent. A generic 'reply to this email' footer, an "
                    "unsolicited sales pitch, or a survey request is false."
                ),
            },
        },
    },
}


def _build_payload(sender: str, subject: str, snippet: str, date: str) -> dict:
    return {
        "model": settings.decisions_model,
        "input": (
            f"From: {sender}\n"
            f"Date: {date}\n"
            f"Subject: {subject}\n"
            f"Body: {snippet}"
        ),
        "questions": {k: v["question"] for k, v in _QUESTIONS.items()},
    }


def _post(payload: dict) -> dict:
    """POST to the Decisions endpoint. Raises on any transport or HTTP error."""
    request = urllib.request.Request(
        _ENDPOINT,
        data=json.dumps(payload).encode(),
        headers={
            "x-goog-api-key": settings.gemini_api_key,
            "Content-Type": "application/json",
        },
    )
    # certifi explicitly: the container's trust store is fine, but a developer's
    # Python.framework install has no CA bundle of its own and fails the handshake,
    # so without this the gate is untestable on a Mac.
    context = ssl.create_default_context(cafile=certifi.where())
    with urllib.request.urlopen(
        request, timeout=settings.decisions_timeout_seconds, context=context
    ) as response:
        return json.load(response)


def ask(sender: str, subject: str, snippet: str, date: str = "") -> dict[str, float] | None:
    """
    Score the gate questions for one email. Returns {question_key: probability},
    or None if the gate is off or the call failed (callers must treat None as
    "no opinion" and leave the classification alone).

    Synchronous — call it through asyncio.to_thread, like every other network
    client here, or it blocks the event loop.
    """
    if not settings.decisions_gate_enabled:
        return None
    if not settings.gemini_api_key:
        logger.warning("Archive gate enabled but GEMINI_API_KEY is unset — skipping.")
        return None

    started = time.monotonic()
    try:
        data = _post(_build_payload(sender, subject, snippet, date))
    except urllib.error.HTTPError as exc:
        # A safety block is a 400 with an error code, not a retriable failure.
        # Either way the gate has no opinion and the original action stands.
        body = ""
        try:
            body = exc.read().decode()[:200]
        except Exception:
            pass
        logger.warning(f"Archive gate HTTP {exc.code} for '{subject[:50]}': {body}")
        return None
    except Exception as exc:
        logger.warning(f"Archive gate unavailable for '{subject[:50]}': {exc}")
        return None

    answers = data.get("answers") or {}
    scores: dict[str, float] = {}
    for key in _QUESTIONS:
        answer = answers.get(key) or {}
        value = answer.get("noul")
        if isinstance(value, (int, float)):
            scores[key] = float(value)

    if not scores:
        logger.warning(f"Archive gate returned no usable answers for '{subject[:50]}'.")
        return None

    elapsed_ms = (time.monotonic() - started) * 1000
    tokens = (data.get("usage") or {}).get("total_input_tokens", 0)
    logger.debug(
        f"Archive gate scored '{subject[:40]}' in {elapsed_ms:.0f}ms "
        f"({tokens} tok): "
        + ", ".join(f"{k}={v:.2f}" for k, v in sorted(scores.items()))
    )
    return scores


def apply(
    triage: TriageResult,
    sender: str,
    subject: str,
    snippet: str,
    date: str = "",
) -> tuple[TriageResult, dict[str, float] | None]:
    """
    Give archive-bound mail a second opinion, and keep it visible if the gate
    objects. Returns (possibly-promoted result, raw scores or None for the log).

    Promotion is one-way, enforced by `outranks`: the gate can raise a category's
    visibility and never lower it. A question firing on mail that is already more
    visible than its promotion target changes nothing.
    """
    if triage.action not in _GATED_ACTIONS:
        return triage, None

    scores = ask(sender, subject, snippet, date)
    if not scores:
        return triage, scores

    threshold = settings.decisions_gate_threshold
    fired = {k: v for k, v in scores.items() if v >= threshold}
    if not fired:
        return triage, scores

    # Highest-ranked promotion among the questions that fired. Sorted by key so
    # an equal-ranking tie resolves the same way on every run.
    best = triage.category
    for key in sorted(fired):
        target = _QUESTIONS[key]["promote_to"]
        if outranks(target, best):
            best = target
    if best == triage.category:
        return triage, scores

    reasons = ", ".join(f"{k}={fired[k]:.2f}" for k in sorted(fired))
    logger.info(
        f"Archive gate held cat {triage.category} ({triage.action}) at cat {best}: "
        f"{reasons} | '{subject[:50]}'"
    )
    return (
        triage.model_copy(
            update={
                "category": best,
                "is_urgent": best <= 2,
                "reasoning": (
                    f"{triage.reasoning} [Archive gate: would have been cat "
                    f"{triage.category} ({triage.action}); {reasons} at or above "
                    f"threshold {threshold}, so it stays visible.]"
                ),
            }
        ),
        scores,
    )
