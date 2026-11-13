#!/usr/bin/env python3
"""
Checks for the archive gate (triage/decisions_gate.py).

    python scripts/test_decisions_gate.py          # offline, no API key needed
    python scripts/test_decisions_gate.py --live   # also calls the real API

The offline checks stub the HTTP layer and pin the three properties that make
the gate safe to leave switched on in production:

  * it only ever RAISES visibility, never lowers it;
  * it FAILS OPEN — any error leaves the original classification alone;
  * with the flag off it makes no network call at all.

Those are the ones worth a regression test. --live adds the behavioural cases
(a real invoice, a real relayed DM, and two lookalikes that must NOT fire),
which need the API and cost about $0.0003 per run.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import settings
from triage import decisions_gate
from triage.schemas import ACTION_MAP, TriageResult, outranks

failures: list[str] = []


def check(name: str, passed: bool, detail: str = "") -> None:
    print(f"  {'PASS' if passed else 'FAIL'}  {name}{f'  — {detail}' if detail else ''}")
    if not passed:
        failures.append(name)


def result(category: int) -> TriageResult:
    return TriageResult(
        category=category,
        is_urgent=False,
        summary="summary",
        reasoning="reason",
        suggested_action=ACTION_MAP.get(category, "ARCHIVE"),
    )


def stub(**scores):
    """Replace the HTTP call with fixed probabilities."""
    return lambda payload: {
        "answers": {k: {"type": "noul", "noul": v, "confidence": v} for k, v in scores.items()},
        "usage": {"total_input_tokens": 600, "total_output_tokens": 0},
    }


def offline() -> None:
    print("\nOffline checks (HTTP stubbed)")
    original_post = decisions_gate._post
    original_flag = settings.decisions_gate_enabled
    settings.decisions_gate_enabled = True
    try:
        # Only archive-bound mail is gated. An ALERT must not even be scored:
        # the gate can only add visibility, and that mail is already visible.
        decisions_gate._post = stub(has_amount_due=0.99, is_relayed_dm=0.99, awaits_reply=0.99)
        out, scores = decisions_gate.apply(result(2), "a@b.com", "subject", "body")
        check("ALERT is not gated", out.category == 2 and scores is None)

        out, scores = decisions_gate.apply(result(5), "a@b.com", "subject", "body")
        check("SUMMARY is not gated", out.category == 5 and scores is None)

        # Every question firing at once must still only promote, and must pick
        # the best-ranked target (cat 2) rather than the last one evaluated.
        out, _ = decisions_gate.apply(result(10), "a@b.com", "subject", "body")
        check("fires -> promotes to the best target", out.category == 2, f"got cat {out.category}")
        check("promotion is one-way", outranks(out.category, 10) or out.category == 10)

        # The reason must survive into the record the dashboard and the Telegram
        # correction flow read back.
        check("reasoning records the gate", "Archive gate" in out.reasoning)

        # Below threshold is a no-op, even if every question is close.
        near = settings.decisions_gate_threshold - 0.01
        decisions_gate._post = stub(has_amount_due=near, is_relayed_dm=near, awaits_reply=near)
        out, scores = decisions_gate.apply(result(10), "a@b.com", "subject", "body")
        check("below threshold does nothing", out.category == 10 and scores is not None)

        # awaits_reply promotes only as far as cat 9 (INBOX, silent). Firing it
        # alone on a cat 8 ARCHIVE must lift the mail into the inbox without
        # escalating it to an alert — the quiet half of the gate's job.
        decisions_gate._post = stub(has_amount_due=0.0, is_relayed_dm=0.0, awaits_reply=0.99)
        out, _ = decisions_gate.apply(result(8), "a@b.com", "subject", "body")
        check("cat 8 + awaits_reply -> cat 9", out.category == 9, f"got cat {out.category}")

        # The one-way guard, tested properly. Every SHIPPING question promotes to
        # cat 2 or cat 9, both more visible than any gated category, so the real
        # questions cannot demote no matter how the code picks among them — which
        # means they cannot detect a broken guard either (confirmed: removing the
        # `outranks` check left this suite green). The guard exists for the
        # question somebody adds later, so the test supplies that question: one
        # whose target is LESS visible than the mail's current category. The gate
        # must refuse it.
        decisions_gate._QUESTIONS["_probe_demote"] = {
            "promote_to": 12,  # TRASH — ranks below everything
            "question": {"type": "noul", "instructions": "probe", "criteria": {}},
        }
        try:
            decisions_gate._post = stub(
                has_amount_due=0.0, is_relayed_dm=0.0, awaits_reply=0.0, _probe_demote=0.99
            )
            out, _ = decisions_gate.apply(result(10), "a@b.com", "subject", "body")
            check("refuses a question that would DEMOTE", out.category == 10,
                  f"got cat {out.category} — the one-way guard is not holding")

            # And a demoting question must not drag down a legitimate promotion
            # happening in the same response.
            decisions_gate._post = stub(
                has_amount_due=0.99, is_relayed_dm=0.0, awaits_reply=0.0, _probe_demote=0.99
            )
            out, _ = decisions_gate.apply(result(10), "a@b.com", "subject", "body")
            check("promotes despite a demoting question", out.category == 2,
                  f"got cat {out.category}")
        finally:
            del decisions_gate._QUESTIONS["_probe_demote"]

        # Fail-open, three ways.
        decisions_gate._post = lambda payload: (_ for _ in ()).throw(RuntimeError("boom"))
        out, scores = decisions_gate.apply(result(10), "a@b.com", "subject", "body")
        check("transport error fails open", out.category == 10 and scores is None)

        decisions_gate._post = lambda payload: {"answers": {}, "usage": {}}
        out, scores = decisions_gate.apply(result(10), "a@b.com", "subject", "body")
        check("empty answers fail open", out.category == 10 and scores is None)

        decisions_gate._post = lambda payload: {"answers": {"has_amount_due": {"noul": None}}}
        out, scores = decisions_gate.apply(result(10), "a@b.com", "subject", "body")
        check("malformed answer fails open", out.category == 10 and scores is None)

        # The flag is the kill switch: no network call may happen when it is off.
        decisions_gate._post = lambda payload: (_ for _ in ()).throw(
            AssertionError("network call made while the gate was disabled")
        )
        settings.decisions_gate_enabled = False
        out, scores = decisions_gate.apply(result(10), "a@b.com", "subject", "body")
        check("disabled makes no network call", out.category == 10 and scores is None)
    finally:
        decisions_gate._post = original_post
        settings.decisions_gate_enabled = original_flag


def live() -> None:
    print("\nLive checks (real API)")
    original_flag = settings.decisions_gate_enabled
    settings.decisions_gate_enabled = True
    try:
        # (sender, subject, body, should_promote). The two negatives are the
        # lookalikes that a naive "mentions money" rule would wrongly promote.
        cases = [
            ("Proptax@poconnor.com", "Property Tax Invoice",
             "Your invoice for property tax representation. Amount due: $450.00, "
             "payable within 30 days.", True),
            ("Nextdoor <reply@rs.email.nextdoor.com>",
             "Shirley just messaged you about Colorful Storage Bin Organizer",
             "Shirley sent you a message about your listing.", True),
            ("Amazon <no-reply@amazon.com>", "Your order has shipped",
             "Your package with 3 items is on its way. Total was $84.12, already charged.", False),
            ("Chase <no.reply.alerts@chase.com>", "Your automatic payment is scheduled",
             "Your AutoPay of $212.00 will be withdrawn on the 14th. No action needed.", False),
        ]
        for sender, subject, body, expected in cases:
            out, scores = decisions_gate.apply(result(10), sender, subject, body)
            if scores is None:
                check(subject[:46], False, "gate returned no scores (API error?)")
                continue
            promoted = out.category != 10
            detail = " ".join(f"{k}={v:.2f}" for k, v in sorted(scores.items()))
            check(f"{'promotes' if expected else 'ignores '} {subject[:40]}",
                  promoted == expected, detail)
    finally:
        settings.decisions_gate_enabled = original_flag


if __name__ == "__main__":
    print(f"threshold={settings.decisions_gate_threshold} model={settings.decisions_model}")
    offline()
    if "--live" in sys.argv:
        live()
    print(f"\n{'ALL CHECKS PASSED' if not failures else f'{len(failures)} FAILED: ' + ', '.join(failures)}")
    sys.exit(1 if failures else 0)
