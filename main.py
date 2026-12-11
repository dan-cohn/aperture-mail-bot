"""
Aperture — Personal Gmail Triage Agent
FastAPI entry point for Cloud Run.
"""
import asyncio
import base64
import hmac
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from google.api_core.exceptions import AlreadyExists
from google.cloud import firestore

from actions.executor import execute, get_thread_floor
from config import settings
from gmail.client import build_gmail_service, get_enriched_snippet
from gmail.pubsub_handler import process_notification
from gmail.watch import setup_watch
from notifications import advisor
from notifications.telegram import TelegramNotifier
from notifications.telegram_commands import handle_message
from notifications.telegram_webhook import handle_callback
from scheduler.digest import send_archive_digest, send_digest
from scheduler.matter_reminder import send_matter_reminder
from scheduler.llm_backoff import LLMBackoffManager
from scheduler.snooze import process_snoozes
from scheduler.unsubscribe_reminder import send_unsubscribe_reminder
from triage.llm_client import TriageUnavailableError, get_triage_client
from radar import router as radar
from triage import decisions_gate
from triage.schemas import TriageResult, outranks

logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
)
logger = logging.getLogger(__name__)

# Shared singletons — initialised once at startup, reused across requests
db: firestore.Client | None = None
telegram: TelegramNotifier | None = None
triage_client = None
backoff_manager = LLMBackoffManager()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global db, telegram, triage_client
    logger.info("Aperture starting up…")
    db = firestore.Client(
        project=settings.gcp_project_id,
        database=settings.firestore_database,
    )
    telegram = TelegramNotifier()
    triage_client = get_triage_client(db=db)
    backoff_manager.configure(telegram=telegram, process_fn=_process_message)
    logger.info(
        f"Ready | project={settings.gcp_project_id} "
        f"| db={settings.firestore_database} "
        f"| llm={settings.llm_provider} ({settings.gemini_model})"
    )
    yield
    logger.info("Aperture shutting down.")


async def _process_message(msg: dict) -> None:
    """Triage and execute a single message. Raises TriageUnavailableError on LLM 503."""
    # Mail Dan sends himself now reaches this point (pubsub_handler no longer drops
    # SENT, so radar items can arrive). Anything self-sent that is NOT radar keeps
    # its old treatment: ignored, and never claimed, so it leaves no trace here.
    if radar.is_self_sent(msg) and not radar.is_radar(msg):
        logger.debug(f"Self-sent, not radar — ignoring {msg['id']}.")
        return

    # Pub/Sub can redeliver the same history record, which would triage and alert
    # the message twice. create() on a deterministic doc id is atomic, so only the
    # first delivery gets past this point.
    claim = db.collection("aperture_processed").document(msg["id"])
    try:
        claim.create({
            "processed_at": firestore.SERVER_TIMESTAMP,
            "subject": msg.get("subject", "")[:120],
        })
    except AlreadyExists:
        logger.info(f"Duplicate delivery for {msg['id']} — already processed, skipping.")
        return

    try:
        if radar.is_radar(msg):
            await radar.handle(msg, await asyncio.to_thread(build_gmail_service, db), db, telegram)
        else:
            await _triage_and_execute(msg)
    except Exception:
        # Release the claim so a retry (LLM backoff queue, Pub/Sub redelivery)
        # can process this message instead of being skipped as a duplicate.
        try:
            claim.delete()
        except Exception as exc:
            logger.warning(f"Could not release claim for {msg['id']}: {exc}")
        raise


def _apply_thread_floor(triage: TriageResult, floor: int | None, msg: dict) -> TriageResult:
    """
    Never let a reply rank a thread lower than it was already classified.

    Each message is triaged on its own, so a reply can read as routine even when
    the thread is already urgent. "Re: Shabbat November 7" assigned the user a
    Torah reading and was archived as cat 8, because the reply mentioned a date
    20 days out, while the thread it replied to was a cat 2 alert.
    """
    if floor is None or not outranks(floor, triage.category):
        return triage
    logger.info(
        f"Thread floor held cat {triage.category} at cat {floor} "
        f"(thread={msg['thread_id']}): '{msg.get('subject', '')[:50]}'"
    )
    return triage.model_copy(update={
        "category": floor,
        "is_urgent": floor <= 2,
        "reasoning": (
            f"{triage.reasoning} [Thread floor: this thread was already "
            f"classified cat {floor}; a reply may not lower it.]"
        ),
    })


def _apply_enrichment_floor(first: TriageResult, second: TriageResult, msg: dict) -> TriageResult:
    """
    Let the full-body second pass improve an alert's summary, never lower its category.

    The second pass exists to put details buried in HTML (codes, amounts, merchant
    names) into the alert text. But its result used to replace the first pass
    wholesale, and a full body is mostly template: tracking links, ad pixels,
    marketing chrome. Over the 30 days to 2026-12-11 it demoted 21 of 102 alerts,
    about 16 of them wrongly: six Google security alerts sent to the digest, a
    bill archived, personal trip threads demoted, and a genuine United account-
    security email sent to unsubscribe. It was right roughly five times
    (forwarded receipts and order confirmations), and a false alert costs a glance
    where a false archive costs a miss — the trade Dan set for the archive gate.

    Same ratchet as the thread floor: the category is the better-ranked of the two
    passes. The second pass's summary is always kept, since that is its job.
    """
    if not outranks(first.category, second.category):
        return second
    logger.info(
        f"Enrichment floor held cat {second.category} at cat {first.category}: "
        f"'{msg.get('subject', '')[:50]}'"
    )
    return second.model_copy(update={
        "category": first.category,
        "is_urgent": first.is_urgent,
        "reasoning": (
            f"{second.reasoning} [Enrichment floor: the first pass said cat "
            f"{first.category}; the full-body pass may refine the summary but not "
            f"lower the category.]"
        ),
    })


async def _triage_and_execute(msg: dict) -> None:
    """Run triage for a single message and carry out the resulting action."""
    # The Gmail and Gemini clients are synchronous. Calling them directly from
    # this coroutine runs their network I/O on the event loop, so a single slow
    # or hung call stalls every other request the container is serving — that is
    # how one wedged Gemini call took the whole service down on 2026-09-25.
    # Hand them to worker threads so the loop stays free to answer /health,
    # Telegram callbacks, and other webhooks.
    gmail_service = await asyncio.to_thread(build_gmail_service, db)
    # Read the floor before triaging: execute() rewrites the thread's labels.
    floor = await asyncio.to_thread(get_thread_floor, gmail_service, msg["thread_id"])
    triage_result = await asyncio.to_thread(
        triage_client.triage,
        sender=msg["sender"],
        subject=msg["subject"],
        snippet=msg["snippet"],
        date=msg["date"],
    )
    triage_result = _apply_thread_floor(triage_result, floor, msg)
    # For ALERT emails, re-triage with the full body so the summary includes
    # details like OTP codes, merchant names, and amounts buried in HTML.
    if triage_result.action == "ALERT":
        enriched = await asyncio.to_thread(get_enriched_snippet, gmail_service, msg["id"])
        if enriched:
            logger.debug(f"Re-triaging ALERT with full body: '{msg['subject'][:60]}'")
            second = await asyncio.to_thread(
                triage_client.triage,
                sender=msg["sender"],
                subject=msg["subject"],
                snippet=enriched,
                date=msg["date"],
            )
            triage_result = _apply_enrichment_floor(triage_result, second, msg)
            # Now always a no-op: the enrichment floor keeps at least the first
            # pass's rank, which already includes the thread floor. Kept so the
            # thread floor still holds if the enrichment floor is ever removed.
            triage_result = _apply_thread_floor(triage_result, floor, msg)

    # Last line of defence before mail is filed away unseen. Only touches
    # ARCHIVE/UNSUBSCRIBE results, only ever makes them more visible, and is a
    # no-op when DECISIONS_GATE_ENABLED is off or the call fails. See
    # triage/decisions_gate.py for why this is a separate model and not a
    # second pass of the main one.
    triage_result, _gate_scores = await asyncio.to_thread(
        decisions_gate.apply,
        triage_result,
        msg["sender"],
        msg["subject"],
        msg["snippet"],
        msg["date"],
    )

    await execute(
        triage=triage_result,
        message_id=msg["id"],
        thread_id=msg["thread_id"],
        sender=msg["sender"],
        subject=msg["subject"],
        gmail_service=gmail_service,
        db=db,
        telegram=telegram,
    )


app = FastAPI(
    title="Aperture",
    description="Personal Gmail Triage Agent",
    version="0.4.0",
    lifespan=lifespan,
)


# ── Auth dependency for internal endpoints ────────────────────────────────────

async def verify_internal_secret(x_aperture_secret: str = Header(...)):
    if not settings.internal_secret:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="INTERNAL_SECRET is not configured.",
        )
    if x_aperture_secret.strip() != settings.internal_secret.strip():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)


# ── Health ────────────────────────────────────────────────────────────────────

@app.get("/health", tags=["ops"])
async def health_check():
    return {
        "status": "ok",
        "project": settings.gcp_project_id,
        "model": settings.gemini_model,
    }


# ── Gmail Pub/Sub Webhook ─────────────────────────────────────────────────────

@app.post("/webhook/gmail", status_code=status.HTTP_204_NO_CONTENT, tags=["webhook"])
async def gmail_webhook(request: Request):
    """
    Receives Gmail push notifications forwarded by Google Pub/Sub.
    Always returns 204 to prevent Pub/Sub from retrying.
    """
    body = await request.json()
    try:
        encoded = body["message"]["data"]
        payload = json.loads(base64.b64decode(encoded).decode("utf-8"))
    except (KeyError, ValueError) as exc:
        logger.error(f"Malformed Pub/Sub envelope: {exc} | raw={str(body)[:200]}")
        return

    email_address = payload.get("emailAddress", "unknown")
    history_id    = str(payload.get("historyId", ""))
    logger.info(f"Pub/Sub notification: email={email_address}, historyId={history_id}")

    if not history_id:
        logger.warning("Notification missing historyId — skipping.")
        return

    try:
        messages = process_notification(history_id, db, build_gmail_service(db))
    except Exception as exc:
        logger.exception(f"Failed to fetch messages for historyId={history_id}: {exc}")
        return

    if not messages:
        return

    logger.info(f"Triaging {len(messages)} new message(s)…")

    for msg in messages:
        # Radar never calls Gemini, so a Gemini outage must not hold it in the
        # backoff queue — it would delay an alert for an outage it cannot hit.
        if backoff_manager.is_blocked() and not radar.is_radar(msg):
            backoff_manager.enqueue(msg)
            continue
        try:
            await _process_message(msg)
        except TriageUnavailableError as exc:
            backoff_manager.enqueue(msg)
            await backoff_manager.on_failure(str(exc))
        except Exception as exc:
            logger.exception(
                f"Error processing message {msg.get('id')} "
                f"('{msg.get('subject', '')[:60]}'): {exc}"
            )


# ── Telegram Callback Webhook ─────────────────────────────────────────────────

@app.post("/webhook/telegram", status_code=status.HTTP_200_OK, tags=["webhook"])
async def telegram_webhook(request: Request):
    """
    Receives Telegram callback queries (button taps on alert messages).
    Verified via X-Telegram-Bot-Api-Secret-Token header.
    """
    if settings.telegram_webhook_secret:
        token = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if token != settings.telegram_webhook_secret:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    update = await request.json()
    callback_query = update.get("callback_query")
    message = update.get("message")

    if callback_query:
        chat_id = str(callback_query.get("message", {}).get("chat", {}).get("id", ""))
        if chat_id == settings.telegram_chat_id:
            await handle_callback(callback_query, db)

    elif message:
        chat_id = str(message.get("chat", {}).get("id", ""))
        text = message.get("text", "").strip()
        if chat_id == settings.telegram_chat_id and text:
            await handle_message(text, db, telegram)

    return {"ok": True}


# ── Advisor (ADAM) ────────────────────────────────────────────────────────────
#
# A credential of its own, not INTERNAL_SECRET: that one also guards every digest
# and maintenance trigger, and the advisor's caller is an outside scheduled task.
# A leaked advisor token can post a question and read replies, and nothing else.

async def verify_advisor_token(x_advisor_token: str = Header(...)):
    if not settings.advisor_api_token:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ADVISOR_API_TOKEN is not configured.",
        )
    # Constant-time: this endpoint is called from outside, so a plain != would
    # leak, through timing, how much of a guessed token was right.
    if not hmac.compare_digest(x_advisor_token.strip(), settings.advisor_api_token.strip()):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)


class AdvisorQuestion(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    context: str = Field(default="", max_length=2000)


@app.post(
    "/internal/advisor-question",
    status_code=status.HTTP_200_OK,
    tags=["advisor"],
    dependencies=[Depends(verify_advisor_token)],
)
async def post_advisor_question(body: AdvisorQuestion):
    """Send the day's question to Dan through ADAM."""
    try:
        return await advisor.send_question(db, body.question, body.context)
    except advisor.AdvisorNotConfigured as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except advisor.AdvisorSendFailed as exc:
        # 502, not 500: Aperture is fine; Telegram refused. The usual cause is that
        # Dan has not pressed Start in ADAM, and the producer should hear that.
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Telegram refused: {exc}")


@app.get(
    "/internal/advisor-replies",
    status_code=status.HTTP_200_OK,
    tags=["advisor"],
    dependencies=[Depends(verify_advisor_token)],
)
async def get_advisor_replies(
    since: datetime | None = Query(default=None, description="ISO 8601; default: the last 7 days"),
):
    """Dan's replies received after `since`, oldest first, each with its question."""
    if since is None:
        since = datetime.now(timezone.utc) - timedelta(days=7)
    elif since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    replies = await asyncio.to_thread(advisor.list_replies, db, since)
    return {"replies": replies}


@app.post("/webhook/advisor", status_code=status.HTTP_200_OK, tags=["webhook"])
async def advisor_webhook(request: Request):
    """
    ADAM's Telegram webhook. Shares TELEGRAM_WEBHOOK_SECRET with Aperture's bot:
    both prove only that a request came from Telegram, and one less secret to rotate
    costs nothing here — ADAM's webhook can write a reply and nothing else.
    """
    if settings.telegram_webhook_secret:
        token = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(token, settings.telegram_webhook_secret):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    await advisor.handle_update(db, await request.json())
    return {"ok": True}


# ── Internal endpoints (Cloud Scheduler) ─────────────────────────────────────

@app.post(
    "/internal/digest/morning",
    status_code=status.HTTP_200_OK,
    tags=["internal"],
    dependencies=[Depends(verify_internal_secret)],
)
async def trigger_morning_digest():
    """Send the morning archive digest. Triggered at 07:30."""
    count = await send_archive_digest(db, telegram)
    return {"dispatched": count}


@app.post(
    "/internal/digest/evening",
    status_code=status.HTTP_200_OK,
    tags=["internal"],
    dependencies=[Depends(verify_internal_secret)],
)
async def trigger_evening_digest():
    """Send the evening inbox digest. Triggered at 17:30."""
    count = await send_digest(db, telegram)
    return {"dispatched": count}


@app.post(
    "/internal/digest",
    status_code=status.HTTP_200_OK,
    tags=["internal"],
    dependencies=[Depends(verify_internal_secret)],
    include_in_schema=False,
)
async def trigger_digest():
    """Legacy alias → evening inbox digest."""
    count = await send_digest(db, telegram)
    return {"dispatched": count}


@app.post(
    "/internal/unsubscribe-reminder",
    status_code=status.HTTP_200_OK,
    tags=["internal"],
    dependencies=[Depends(verify_internal_secret)],
)
async def trigger_unsubscribe_reminder():
    """Send the weekly Aperture/Unsubscribe summary. Triggered Sundays 10:00."""
    gmail_service = build_gmail_service(db)
    count = await send_unsubscribe_reminder(db, gmail_service, telegram)
    return {"found": count}


@app.post(
    "/internal/renew-watch",
    status_code=status.HTTP_200_OK,
    tags=["internal"],
    dependencies=[Depends(verify_internal_secret)],
)
async def trigger_renew_watch():
    """Renew the Gmail push watch (expires every 7 days). Triggered every 5 days."""
    response = setup_watch(db)
    return {"history_id": response["historyId"], "expiration": response["expiration"]}


@app.post(
    "/internal/process-snoozes",
    status_code=status.HTTP_200_OK,
    tags=["internal"],
    dependencies=[Depends(verify_internal_secret)],
)
async def trigger_process_snoozes():
    """Re-fire alerts for expired snoozes. Triggered every 15 minutes."""
    count = await process_snoozes(db, telegram)
    return {"fired": count}


@app.post(
    "/internal/matter-reminder",
    status_code=status.HTTP_200_OK,
    tags=["internal"],
    dependencies=[Depends(verify_internal_secret)],
)
async def trigger_matter_reminder():
    """Send the Matter reading queue reminder. Triggered daily at 20:00."""
    await send_matter_reminder(telegram)
    return {"ok": True}


@app.post(
    "/internal/dashboard/stop",
    status_code=status.HTTP_200_OK,
    tags=["internal"],
    dependencies=[Depends(verify_internal_secret)],
)
async def trigger_dashboard_stop():
    """Scale aperture-dashboard to min-instances=0. Called by Cloud Tasks after 1h."""
    from notifications.telegram_commands import _revert_dashboard
    await _revert_dashboard(db, telegram)
    return {"ok": True}
