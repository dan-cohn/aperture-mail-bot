"""
ADAM — the advisor bot. A daily question out, Dan's reply back.

WHY A SEPARATE BOT. A separate bot is a separate Telegram chat, so its
notifications can be muted (say, overnight) without muting Aperture's fraud and
security alerts. That, not tidiness, is the reason; collapsing the two into one
bot to save a token would quietly take that away.

WHY HTTP AND NOT EMAIL. The brief first had the question arrive as an
[ADVISOR:Q] email and the reply mailed back under a label. Both directions are
now plain HTTP against Aperture (main.py /internal/advisor-*): Gmail as a message
bus between two of Dan's own systems costs a round-trip, a label to maintain, and
self-addressed mail the classifier then has to be taught to leave alone.

Flow:
  producer --POST /internal/advisor-question--> send_question() --> ADAM chat
  Dan replies in the ADAM chat --> /webhook/advisor --> handle_update() --> Firestore
  producer --GET /internal/advisor-replies--> list_replies()
"""
import asyncio
import logging
from datetime import datetime, timezone

import httpx
from google.cloud import firestore
from google.cloud.firestore_v1 import FieldFilter

from config import settings

logger = logging.getLogger(__name__)

_QUESTIONS = "aperture_advisor_questions"
_REPLIES = "aperture_advisor_replies"


class AdvisorNotConfigured(Exception):
    """ADVISOR_BOT_TOKEN is unset, so ADAM cannot send anything."""


class AdvisorSendFailed(Exception):
    """Telegram refused the message (most often: Dan has not pressed Start in ADAM yet)."""


def _api(method: str) -> str:
    return f"https://api.telegram.org/bot{settings.advisor_bot_token}/{method}"


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def send_question(db: firestore.Client, question: str, context: str = "") -> dict:
    """Post the day's question to Dan's ADAM chat and record it, so a reply can be tied back."""
    if not settings.advisor_bot_token:
        raise AdvisorNotConfigured("ADVISOR_BOT_TOKEN is not set.")

    body = f"<b>{_escape(question)}</b>"
    if context:
        body += f"\n\n<i>{_escape(context)}</i>"
    body += "\n\n<i>Reply to this message to answer.</i>"

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            _api("sendMessage"),
            json={"chat_id": settings.telegram_chat_id, "text": body, "parse_mode": "HTML"},
        )
    data = resp.json()
    if not data.get("ok"):
        # "chat not found" means Dan has never opened ADAM: a bot may not start a
        # conversation. Surfaced to the caller rather than swallowed, so the
        # producer learns its question did not arrive.
        raise AdvisorSendFailed(data.get("description", f"HTTP {resp.status_code}"))

    tg_id = data["result"]["message_id"]
    now = datetime.now(timezone.utc)
    ref = db.collection(_QUESTIONS).document()
    # Firestore's client is synchronous; off the event loop, as everywhere in
    # Aperture since a blocking call took the whole service down on 2026-09-25.
    await asyncio.to_thread(ref.set, {
        "question": question,
        "context": context,
        "asked_at": now,
        "telegram_message_id": tg_id,
    })
    logger.info(f"Advisor question sent: id={ref.id} tg={tg_id} '{question[:60]}'")
    return {"question_id": ref.id, "telegram_message_id": tg_id, "asked_at": now.isoformat()}


def _question_for(db: firestore.Client, message: dict) -> str | None:
    """
    Which question is this reply answering? A Telegram reply-to names it exactly;
    a plain message in the chat is taken as answering the most recent question.
    """
    replied_to = (message.get("reply_to_message") or {}).get("message_id")
    if replied_to:
        hits = list(
            db.collection(_QUESTIONS)
            .where(filter=FieldFilter("telegram_message_id", "==", replied_to))
            .limit(1)
            .stream()
        )
        if hits:
            return hits[0].id
    latest = list(
        db.collection(_QUESTIONS).order_by("asked_at", direction=firestore.Query.DESCENDING).limit(1).stream()
    )
    return latest[0].id if latest else None


async def handle_update(db: firestore.Client, update: dict) -> None:
    """Store Dan's reply from the ADAM chat. Anything not from Dan's own chat is ignored."""
    message = update.get("message") or {}
    chat_id = str((message.get("chat") or {}).get("id", ""))
    text = (message.get("text") or "").strip()
    if chat_id != settings.telegram_chat_id or not text:
        return
    if text.startswith("/start"):
        await _say("ADAM is connected. Your daily question will arrive here around 8 am Central.")
        return

    question_id = await asyncio.to_thread(_question_for, db, message)
    await asyncio.to_thread(db.collection(_REPLIES).add, {
        "question_id": question_id,
        "text": text,
        "replied_at": datetime.now(timezone.utc),
        "telegram_message_id": message.get("message_id"),
    })
    logger.info(f"Advisor reply stored for question={question_id}: '{text[:60]}'")
    await _say("Got it. Saved for the next run.")


async def _say(text: str) -> None:
    """Best-effort acknowledgement in the ADAM chat."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(_api("sendMessage"), json={"chat_id": settings.telegram_chat_id, "text": text})
    except Exception as exc:
        logger.warning(f"ADAM acknowledgement failed: {exc}")


def list_replies(db: firestore.Client, since: datetime) -> list[dict]:
    """Replies received after `since`, oldest first, each joined to the question it answers."""
    docs = (
        db.collection(_REPLIES)
        .where(filter=FieldFilter("replied_at", ">", since))
        .order_by("replied_at")
        .stream()
    )
    questions: dict[str, dict] = {}
    out = []
    for doc in docs:
        r = doc.to_dict()
        qid = r.get("question_id")
        if qid and qid not in questions:
            q = db.collection(_QUESTIONS).document(qid).get()
            questions[qid] = q.to_dict() if q.exists else {}
        out.append({
            "question_id": qid,
            "question": questions.get(qid, {}).get("question") if qid else None,
            "text": r.get("text", ""),
            "replied_at": r["replied_at"].isoformat(),
        })
    return out
