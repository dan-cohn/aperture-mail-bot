"""
Radar router — deterministic delivery for items from Dan's own signal producers.

THE CONTRACT (settled with Dan 2026-12-11; spec at
https://claude.ai/artifact/KRHqjTs2EbN1xYNLdrvfRP). A producer emails
dan.m.cohn+radar@gmail.com from Dan's own account, with [RADAR:NOW] or
[RADAR:READ] leading the subject. Aperture routes it WITHOUT the classifier:
the address and the tag already settle the outcome, so asking a model would only
add cost, latency and the misrouting the thread floor and archive gate exist to
contain.

WHY BOTH THE ADDRESS AND "SENT". A plus-address is not a secret — anyone can mail
+radar. Since radar skips the classifier entirely, honouring the address alone
would let any outsider buy a Telegram alert and put arbitrary links in Dan's
Matter queue. Gmail applies SENT only to mail Dan's own account sent, and an
outside sender cannot forge a label. So radar = recipient matches +radar AND the
message is SENT. A +radar message without SENT is not rejected; it simply falls
through to ordinary triage like any other mail.

ORDER OF CHECKS, and why:
  1. Dedupe by normalized URL (30 days). A repeat never alerts and never saves.
     It runs before the cap so a repeat cannot spend an alert slot.
  2. NOW cap (5 per rolling 7 days). Over the cap, NOW is demoted to READ —
     nothing is dropped, it just arrives quietly. This cap is the whole difference
     between "Aperture is the only interrupt authority" (principle 1 of Dan's
     Signal and Advisor Brief) and Aperture merely relaying whatever a producer
     marks urgent.
  3. Deliver: NOW -> cat 1 alert; READ -> cat 9, left UNREAD, links saved to Matter.

Known limit, accepted: overflow demotes in ARRIVAL order, so the first five NOW
items of a week win, not the five most important. Dan was told; the remedy if it
matters is reserved slots per topic group, not a bigger number.
"""
import asyncio
import hashlib
import html
import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from google.api_core.exceptions import AlreadyExists
from google.cloud import firestore

from actions.executor import execute_radar
from config import settings
from gmail.client import get_body_urls, get_enriched_snippet
from matter.client import MatterClient
from notifications.telegram import TelegramNotifier
from triage.schemas import TriageResult

logger = logging.getLogger(__name__)

_SEEN_COLLECTION = "aperture_radar_seen"
_CAP_DOC = ("aperture_config", "radar_now_window")

# A READ email bundles a run's items; bound how many links one email may push into
# Matter, so a malformed or runaway producer cannot flood the reading queue.
_MAX_MATTER_SAVES_PER_EMAIL = 15

# Tag after any reply/forward prefixes: "Re: Fwd: [RADAR:NOW] …" still routes.
_TAG_RE = re.compile(r"^\s*(?:(?:re|fwd?|fw)\s*:\s*)*\[radar:(now|read)\]", re.IGNORECASE)

# Query parameters that identify a click, not a page. Two links differing only in
# these are the same story and must dedupe together.
# Deliberately NOT "s": on many sites ?s= is the search query, so dropping it would
# collapse different pages into one and silently suppress a real item.
_TRACKING_PARAMS = {"fbclid", "gclid", "dclid", "mc_cid", "mc_eid", "igshid", "ref", "ref_src", "si"}


# ── Recognition ───────────────────────────────────────────────────────────────

def is_self_sent(msg: dict) -> bool:
    """Mail Dan's own account sent (and, reaching here, also delivered to his inbox)."""
    return "SENT" in (msg.get("label_ids") or [])


def is_radar(msg: dict) -> bool:
    """Addressed to the radar plus-address AND sent by Dan's own account."""
    if not is_self_sent(msg):
        return False
    tag = re.escape(settings.radar_address_tag.lower())
    return re.search(rf"\+{tag}@", msg.get("recipients", "")) is not None


def tier_of(subject: str) -> str:
    """'NOW' or 'READ'. A missing or unrecognised tag is READ — the quiet path, never the loud one."""
    match = _TAG_RE.match(subject or "")
    return match.group(1).upper() if match else "READ"


# ── Dedupe ────────────────────────────────────────────────────────────────────

def normalize_url(url: str) -> str:
    """
    Canonical form for dedupe: lower-case scheme and host, no www., no fragment, no
    tracking parameters, remaining parameters sorted, no trailing slash. Path case
    is kept — on most servers /Article and /article are different pages.
    """
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if parts.port and parts.port not in (80, 443):
        host = f"{host}:{parts.port}"
    query = sorted(
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    )
    path = parts.path.rstrip("/") or ""
    return urlunsplit(("https", host, path, urlencode(query), ""))


def _url_key(url: str) -> str:
    return hashlib.sha256(normalize_url(url).encode()).hexdigest()[:40]


def claim_url(db: firestore.Client, url: str, now: datetime) -> bool:
    """
    Record a URL as delivered. True if it is new (or its last sighting has aged out
    of the dedupe window); False if it is a repeat. create() is atomic, so two
    producers sending the same story at once cannot both win.
    """
    ref = db.collection(_SEEN_COLLECTION).document(_url_key(url))
    record = {"url": normalize_url(url), "seen_at": now}
    try:
        ref.create(record)
        return True
    except AlreadyExists:
        pass
    seen_at = (ref.get().to_dict() or {}).get("seen_at")
    if seen_at and seen_at > now - timedelta(days=settings.radar_dedupe_days):
        return False
    ref.set(record)  # aged out: a story resurfacing after the window is news again
    return True


# ── NOW cap ───────────────────────────────────────────────────────────────────

def take_now_slot(db: firestore.Client, now: datetime) -> bool:
    """
    Spend one NOW slot if the rolling window has room. One document holds the send
    times and is updated in a transaction, so concurrent deliveries cannot both take
    the last slot. A rolling window, not a calendar week, so a Sunday burst cannot
    borrow against Monday.
    """
    ref = db.collection(_CAP_DOC[0]).document(_CAP_DOC[1])
    cutoff = now - timedelta(days=settings.radar_now_window_days)

    @firestore.transactional
    def _txn(transaction) -> bool:
        snap = ref.get(transaction=transaction)
        sent = [t for t in (snap.to_dict() or {}).get("sent", []) if t > cutoff]
        allowed = len(sent) < settings.radar_now_cap
        if allowed:
            sent.append(now)
        transaction.set(ref, {"sent": sent, "updated_at": now})
        return allowed

    return _txn(db.transaction())


# ── Delivery ──────────────────────────────────────────────────────────────────

# Alert body limit. Telegram rejects a message over 4096 characters outright, and
# the alert adds a header, From and Subject lines, so stay well clear. A producer
# writes a few lines per item; this only ever bites on a runaway body.
_SUMMARY_MAX_CHARS = 1500


def _summary_from(text: str) -> str:
    """
    The producer's text for the alert: links removed, entities decoded, whitespace
    collapsed, capped at _SUMMARY_MAX_CHARS.

    Built from the full BODY, not Gmail's snippet. The snippet stops near 200
    characters with the source link counting against that, so the first live NOW
    test (2026-12-11) arrived cut off mid-sentence; and the snippet spells
    characters as HTML entities, which the alert's own escaping then showed
    literally ("Aperture&#39;s").
    """
    text = html.unescape(text or "")
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > _SUMMARY_MAX_CHARS:
        text = text[: _SUMMARY_MAX_CHARS].rsplit(" ", 1)[0] + " …"
    return text or "(no summary)"


def _result(category: int, summary: str, reasoning: str) -> TriageResult:
    return TriageResult(
        category=category,
        is_urgent=category <= 2,
        summary=summary,
        reasoning=f"[Radar] {reasoning}",
        suggested_action="ALERT" if category <= 2 else "INBOX",
    )


async def handle(msg: dict, gmail_service, db: firestore.Client, telegram: TelegramNotifier) -> None:
    """Route one radar item. Blocking clients run in worker threads, as everywhere else."""
    now = datetime.now(timezone.utc)
    tier = tier_of(msg.get("subject", ""))
    urls = await asyncio.to_thread(get_body_urls, gmail_service, msg["id"])
    body = await asyncio.to_thread(get_enriched_snippet, gmail_service, msg["id"], _SUMMARY_MAX_CHARS * 2)
    # Fall back to the snippet only if the body could not be read at all.
    summary = _summary_from(body if body is not None else msg.get("snippet", ""))
    subject = msg.get("subject", "")

    alert = False
    keep_unread = True
    to_save: list[str] = []

    if tier == "NOW":
        primary = urls[0] if urls else None
        if primary and not await asyncio.to_thread(claim_url, db, primary, now):
            # Seen inside the window: no second alert, no second save. Filed read,
            # since Dan has, by definition, already been told about it.
            keep_unread = False
            reasoning = f"NOW item is a repeat of {normalize_url(primary)} (within {settings.radar_dedupe_days} days); filed quietly."
        elif await asyncio.to_thread(take_now_slot, db, now):
            alert = True
            reasoning = "NOW item delivered as an alert."
        else:
            to_save = [primary] if primary else []
            reasoning = (
                f"NOW item demoted to READ: the cap of {settings.radar_now_cap} alerts per "
                f"{settings.radar_now_window_days} days is used up."
            )
    else:
        fresh = []
        for url in urls:
            if await asyncio.to_thread(claim_url, db, url, now):
                fresh.append(url)
        to_save = fresh
        if urls and not fresh:
            keep_unread = False
            reasoning = f"READ item: all {len(urls)} link(s) already delivered within {settings.radar_dedupe_days} days; filed quietly."
        else:
            reasoning = f"READ item: {len(fresh)} new link(s) of {len(urls)}."

    saved = 0
    if to_save and settings.matter_api_key:
        matter = MatterClient(settings.matter_api_key)
        for url in to_save[:_MAX_MATTER_SAVES_PER_EMAIL]:
            if await matter.save_url(url):
                saved += 1
        reasoning += f" Saved {saved} to Matter."
        if len(to_save) > _MAX_MATTER_SAVES_PER_EMAIL:
            reasoning += f" Capped at {_MAX_MATTER_SAVES_PER_EMAIL}; {len(to_save) - _MAX_MATTER_SAVES_PER_EMAIL} not saved."

    logger.info(f"Radar {tier}: {reasoning} | '{subject[:60]}'")

    await execute_radar(
        triage=_result(1 if alert else 9, summary, reasoning),
        message_id=msg["id"],
        thread_id=msg["thread_id"],
        sender=msg.get("sender", ""),
        subject=subject,
        keep_unread=keep_unread,
        gmail_service=gmail_service,
        db=db,
        telegram=telegram,
    )
