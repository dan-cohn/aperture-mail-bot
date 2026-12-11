#!/usr/bin/env python3
"""
Checks for the advisor endpoints and ADAM webhook (notifications/advisor.py).

    python scripts/test_advisor.py

Drives the real FastAPI app in-process. Telegram is stubbed (nothing is sent);
Firestore is real but under throwaway collection names, deleted afterwards.
The point is the security surface — the advisor token and the webhook secret —
plus the reply round trip the producer depends on.
"""
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient
from google.cloud import firestore

import main
from config import settings
from notifications import advisor

failures: list[str] = []


def check(name: str, passed: bool, detail: str = "") -> None:
    print(f"  {'PASS' if passed else 'FAIL'}  {name}{f'  — {detail}' if detail else ''}")
    if not passed:
        failures.append(name)


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def json(self):
        return self._payload


class FakeTelegram:
    """Stands in for httpx.AsyncClient; records sends, answers like Telegram."""
    sent: list[dict] = []
    refuse = False
    next_id = 1000

    def __init__(self, *a, **kw): ...
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False

    async def post(self, url, json=None):
        FakeTelegram.sent.append(json)
        if FakeTelegram.refuse:
            return FakeResponse({"ok": False, "description": "Bad Request: chat not found"}, 400)
        FakeTelegram.next_id += 1
        return FakeResponse({"ok": True, "result": {"message_id": FakeTelegram.next_id}})


def main_checks() -> None:
    run = uuid.uuid4().hex[:8]
    advisor._QUESTIONS = f"zz_test_adv_q_{run}"
    advisor._REPLIES = f"zz_test_adv_r_{run}"
    advisor.httpx.AsyncClient = FakeTelegram

    db = firestore.Client(project=settings.gcp_project_id, database=settings.firestore_database)
    main.db = db
    real = dict(api=settings.advisor_api_token, bot=settings.advisor_bot_token,
                hook=settings.telegram_webhook_secret)
    settings.advisor_api_token = "adv-test-token"
    settings.advisor_bot_token = "123:test"
    settings.telegram_webhook_secret = "hook-test-secret"
    client = TestClient(main.app)
    good = {"X-Advisor-Token": "adv-test-token"}

    try:
        print("\nAdvisor token")
        r = client.post("/internal/advisor-question", json={"question": "Q?"})
        check("no token -> rejected", r.status_code in (401, 403, 422), str(r.status_code))
        r = client.post("/internal/advisor-question", json={"question": "Q?"}, headers={"X-Advisor-Token": "wrong"})
        check("wrong token -> 403", r.status_code == 403, str(r.status_code))
        r = client.post("/internal/advisor-question", json={"question": "Q?"},
                        headers={"X-Aperture-Secret": settings.internal_secret or "x"})
        check("INTERNAL_SECRET does NOT open advisor endpoints", r.status_code in (401, 403, 422), str(r.status_code))
        r = client.post("/internal/digest", headers=good)
        check("advisor token does NOT open other internal endpoints", r.status_code in (401, 403, 422), str(r.status_code))
        r = client.get("/internal/advisor-replies", headers={"X-Advisor-Token": "wrong"})
        check("replies endpoint also guarded", r.status_code == 403, str(r.status_code))

        settings.advisor_api_token = ""
        r = client.post("/internal/advisor-question", json={"question": "Q?"}, headers=good)
        check("unconfigured token -> 503, never open", r.status_code == 503, str(r.status_code))
        settings.advisor_api_token = "adv-test-token"

        print("\nQuestion out")
        r = client.post("/internal/advisor-question", json={"question": "First <question>?", "context": "ctx"}, headers=good)
        check("question accepted", r.status_code == 200, r.text[:120])
        q1 = r.json()
        check("sent to Dan's chat id", FakeTelegram.sent[-1]["chat_id"] == settings.telegram_chat_id)
        check("HTML is escaped", "&lt;question&gt;" in FakeTelegram.sent[-1]["text"])
        r = client.post("/internal/advisor-question", json={"question": ""}, headers=good)
        check("empty question rejected", r.status_code == 422, str(r.status_code))

        FakeTelegram.refuse = True
        r = client.post("/internal/advisor-question", json={"question": "Q?"}, headers=good)
        check("Telegram refusal surfaces as 502", r.status_code == 502 and "chat not found" in r.text, r.text[:120])
        FakeTelegram.refuse = False
        r = client.post("/internal/advisor-question", json={"question": "Second?"}, headers=good)
        q2 = r.json()

        print("\nReply in")
        hook = {"X-Telegram-Bot-Api-Secret-Token": "hook-test-secret"}
        chat = {"id": int(settings.telegram_chat_id)}
        upd = lambda text, **m: {"message": {"message_id": 5000 + len(text), "chat": chat, "text": text, **m}}

        r = client.post("/webhook/advisor", json=upd("forged"), headers={"X-Telegram-Bot-Api-Secret-Token": "nope"})
        check("webhook with wrong secret -> 403", r.status_code == 403, str(r.status_code))
        client.post("/webhook/advisor", json={"message": {"chat": {"id": 42}, "text": "stranger"}}, headers=hook)
        client.post("/webhook/advisor",
                    json=upd("Answer to the first", reply_to_message={"message_id": q1["telegram_message_id"]}),
                    headers=hook)
        client.post("/webhook/advisor", json=upd("Plain answer"), headers=hook)

        r = client.get("/internal/advisor-replies", params={"since": "2000-01-01T00:00:00Z"}, headers=good)
        replies = r.json().get("replies", [])
        texts = [x["text"] for x in replies]
        check("stranger's message is not stored", "stranger" not in texts, str(texts))
        check("forged webhook message is not stored", "forged" not in texts)
        check("both of Dan's replies stored, oldest first", texts == ["Answer to the first", "Plain answer"], str(texts))
        by_text = {x["text"]: x for x in replies}
        check("reply-to ties to the question it quotes",
              by_text.get("Answer to the first", {}).get("question_id") == q1["question_id"])
        check("plain reply ties to the latest question",
              by_text.get("Plain answer", {}).get("question_id") == q2["question_id"])
        check("reply carries its question text", by_text.get("Plain answer", {}).get("question") == "Second?")

        r = client.get("/internal/advisor-replies", params={"since": "2999-01-01T00:00:00Z"}, headers=good)
        check("since filters", r.json().get("replies") == [], r.text[:80])
    finally:
        settings.advisor_api_token, settings.advisor_bot_token, settings.telegram_webhook_secret = (
            real["api"], real["bot"], real["hook"])
        for coll in (advisor._QUESTIONS, advisor._REPLIES):
            for doc in db.collection(coll).stream():
                doc.reference.delete()


if __name__ == "__main__":
    main_checks()
    print(f"\n{'ALL CHECKS PASSED' if not failures else f'{len(failures)} FAILED: ' + ', '.join(failures)}")
    sys.exit(1 if failures else 0)
