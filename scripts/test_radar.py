#!/usr/bin/env python3
"""
Checks for radar routing (radar/router.py).

    python scripts/test_radar.py

Pure checks (tag parsing, URL normalization, recognition) need nothing. The dedupe
and cap checks run against REAL Firestore, because the cap's correctness lives in
a Firestore transaction that a fake would not exercise — but under test-only
document names, deleted afterwards, so no real alert slot or seen-URL is touched.
Gmail, Matter and Telegram are stubbed: nothing is sent and nothing is saved.
"""
import asyncio
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from google.cloud import firestore

from config import settings
from radar import router

failures: list[str] = []


def check(name: str, passed: bool, detail: str = "") -> None:
    print(f"  {'PASS' if passed else 'FAIL'}  {name}{f'  — {detail}' if detail else ''}")
    if not passed:
        failures.append(name)


def pure() -> None:
    print("\nRecognition and parsing")
    me = "dan.m.cohn"
    radar_msg = {"label_ids": ["SENT", "INBOX"], "recipients": f"{me}+radar@gmail.com"}
    check("SENT + plus-address is radar", router.is_radar(radar_msg))
    check("plus-address WITHOUT SENT is not radar (outsider)",
          not router.is_radar({"label_ids": ["INBOX"], "recipients": f"{me}+radar@gmail.com"}))
    check("SENT without plus-address is not radar (note to self)",
          not router.is_radar({"label_ids": ["SENT", "INBOX"], "recipients": f"{me}@gmail.com"}))
    check("+radarx@ does not match +radar@",
          not router.is_radar({"label_ids": ["SENT", "INBOX"], "recipients": f"{me}+radarx@gmail.com"}))

    check("[RADAR:NOW] -> NOW", router.tier_of("[RADAR:NOW] Big news") == "NOW")
    check("lower-case tag -> NOW", router.tier_of("[radar:now] big news") == "NOW")
    check("Re: Fwd: prefixes survive", router.tier_of("Re: Fwd: [RADAR:NOW] x") == "NOW")
    check("[RADAR:READ] -> READ", router.tier_of("[RADAR:READ] reading") == "READ")
    check("missing tag -> READ (quiet path)", router.tier_of("no tag here") == "READ")
    check("tag mid-subject does not count", router.tier_of("About [RADAR:NOW] tags") == "READ")

    n = router.normalize_url
    check("tracking params dropped",
          n("https://Example.com/a?utm_source=x&id=7&fbclid=y") == n("https://example.com/a?id=7"))
    check("www, trailing slash, fragment, scheme ignored",
          n("http://www.example.com/a/#top") == n("https://example.com/a"))
    check("param order ignored", n("https://x.com/p?b=2&a=1") == n("https://x.com/p?a=1&b=2"))
    check("?s= (search) is KEPT", n("https://x.com/?s=foo") != n("https://x.com/?s=bar"))
    check("path case is kept", n("https://x.com/Article") != n("https://x.com/article"))


def extraction() -> None:
    """The exact shape of the first live radar email (2026-12-11), which exposed this."""
    print("\nLink extraction (Gmail-wrapped links)")
    import base64
    import gmail.client as gc
    wrapped = ("https://www.google.com/url?q=https://example.com/aperture-radar-live-test"
               "&source=gmail&ust=1797103107824000&sa=E")
    b64 = lambda t: base64.urlsafe_b64encode(t.encode()).decode()
    payload = {"payload": {"parts": [
        {"mimeType": "text/plain", "body": {"data": b64(wrapped + "\nThe so-what.")}},
        {"mimeType": "text/html", "body": {"data": b64("<div>" + wrapped.replace("&", "&amp;") + "<br/></div>")}},
    ]}}
    real_get = gc.get_message
    gc.get_message = lambda svc, mid, fmt="full": payload
    try:
        urls = gc.get_body_urls(None, "x")
    finally:
        gc.get_message = real_get
    check("redirect unwrapped to the real link, text+HTML counted once",
          urls == ["https://example.com/aperture-radar-live-test"], str(urls))
    later = wrapped.replace("1797103107824000", "1797999999999999")
    check("same story sent later dedupes (ust differs per send)",
          router.normalize_url(gc._unwrap(wrapped)) == router.normalize_url(gc._unwrap(later)))
    check("a Google search link is NOT unwrapped",
          gc._unwrap("https://www.google.com/search?q=https://x.com") == "https://www.google.com/search?q=https://x.com")


def with_test_storage():
    """Point the router at throwaway Firestore names for the duration of a check."""
    run = uuid.uuid4().hex[:8]
    router._SEEN_COLLECTION = f"zz_test_radar_seen_{run}"
    router._CAP_DOC = ("zz_test_radar", f"now_window_{run}")
    return run


def cleanup(db) -> None:
    for doc in db.collection(router._SEEN_COLLECTION).stream():
        doc.reference.delete()
    db.collection(router._CAP_DOC[0]).document(router._CAP_DOC[1]).delete()


def storage(db) -> None:
    print("\nDedupe and cap (real Firestore, test-only documents)")
    now = datetime.now(timezone.utc)
    url = "https://example.com/story?utm_source=feed"
    check("first sighting is new", router.claim_url(db, url, now))
    check("same story, different tracking, is a repeat",
          not router.claim_url(db, "https://www.example.com/story/", now))
    later = now + timedelta(days=settings.radar_dedupe_days + 1)
    check("resurfaces as new after the window", router.claim_url(db, url, later))

    cap = settings.radar_now_cap
    got = [router.take_now_slot(db, now + timedelta(minutes=i)) for i in range(cap + 2)]
    check(f"exactly {cap} slots in a window", got == [True] * cap + [False, False], str(got))
    after = now + timedelta(days=settings.radar_now_window_days, minutes=1)
    check("slot frees up once the oldest ages out", router.take_now_slot(db, after))


def delivery(db) -> None:
    print("\nDelivery decisions (Gmail, Matter, Telegram stubbed)")
    delivered: list[dict] = []
    saved: list[str] = []

    async def fake_execute(**kw):
        delivered.append(kw)

    async def fake_save(self, url):
        saved.append(url)
        return "itm_test"

    router.execute_radar = fake_execute
    router.MatterClient.save_url = fake_save
    original_key = settings.matter_api_key
    settings.matter_api_key = settings.matter_api_key or "test"

    def run(subject: str, urls: list[str], body: str | None = None):
        delivered.clear(); saved.clear()
        router.get_body_urls = lambda svc, mid: urls
        # The alert text now comes from the full body. None = Gmail could not serve
        # it, which is the only case that falls back to the snippet.
        router.get_enriched_snippet = lambda svc, mid, n: body
        msg = {"id": "m1", "thread_id": "t1", "sender": "me", "subject": subject,
               "snippet": f"{urls[0] if urls else ''} The so-what line.",
               "label_ids": ["SENT", "INBOX"], "recipients": "x+radar@gmail.com"}
        asyncio.run(router.handle(msg, None, db, telegram=None))
        return delivered[-1]

    try:
        u = f"https://example.org/{uuid.uuid4().hex}"
        d = run("[RADAR:NOW] Launch", [u])
        check("NOW -> cat 1 alert, unread", d["triage"].category == 1 and d["keep_unread"])
        check("NOW alert is not also saved to Matter", saved == [])
        check("unreadable body falls back to the snippet", d["triage"].summary == "The so-what line.")

        # The first live NOW test (2026-12-11) arrived cut off: the alert was built
        # from Gmail's ~200-char snippet, with the link eating most of it.
        long_body = (f"{u}\n" + "Dan&#39;s client announced a partnership. " * 12 + "END-OF-BODY")
        d = run("[RADAR:NOW] Long one", [f"https://example.org/{uuid.uuid4().hex}"], body=long_body)
        summary = d["triage"].summary
        check("alert text is the FULL body, not a 200-char snippet",
              summary.endswith("END-OF-BODY") and len(summary) > 400, f"{len(summary)} chars")
        check("HTML entities decoded (no literal &#39;)", "&#39;" not in summary and "Dan's" in summary)
        check("source link stripped from alert text", "http" not in summary)

        huge = "word " * 2000
        d = run("[RADAR:READ] Runaway body", [f"https://example.org/{uuid.uuid4().hex}"], body=huge)
        check(f"alert text capped near {router._SUMMARY_MAX_CHARS} chars (Telegram max 4096)",
              len(d["triage"].summary) <= router._SUMMARY_MAX_CHARS + 2, f"{len(d['triage'].summary)} chars")

        # Dedupe must run BEFORE the cap: a repeat may not spend an alert slot.
        # Asked by the digest session, 2026-12-11. The checks below would pass with
        # the order swapped (both end with the over-cap item demoted), so this one
        # reads the window directly.
        window = db.collection(router._CAP_DOC[0]).document(router._CAP_DOC[1])
        slots_before = len((window.get().to_dict() or {}).get("sent", []))
        d = run("[RADAR:NOW] Same launch, new headline", [u + "?utm_campaign=z"])
        slots_after = len((window.get().to_dict() or {}).get("sent", []))
        check("a repeat does not spend an alert slot", slots_after == slots_before,
              f"slots {slots_before} -> {slots_after}")
        check("repeat NOW does not alert", d["triage"].category == 9)
        check("repeat NOW is filed read", d["keep_unread"] is False)
        check("repeat NOW is not saved", saved == [])

        for i in range(settings.radar_now_cap):  # use up the rest of the window
            run("[RADAR:NOW] filler", [f"https://example.org/{uuid.uuid4().hex}"])
        v = f"https://example.org/{uuid.uuid4().hex}"
        d = run("[RADAR:NOW] Over the cap", [v])
        check("over-cap NOW is demoted to READ", d["triage"].category == 9 and d["keep_unread"])
        check("demoted NOW is saved to Matter", saved == [v])
        check("demotion is explained in the record", "demoted" in d["triage"].reasoning)

        a, b = f"https://example.net/{uuid.uuid4().hex}", f"https://example.net/{uuid.uuid4().hex}"
        d = run("[RADAR:READ] Today's reading", [a, b, u])
        check("READ -> cat 9, unread", d["triage"].category == 9 and d["keep_unread"])
        check("READ saves only links not seen before", saved == [a, b], str(saved))

        d = run("[RADAR:READ] Rerun", [a, b])
        check("READ of only repeats is filed read", d["keep_unread"] is False and saved == [])

        w = f"https://example.net/{uuid.uuid4().hex}"
        d = run("untagged item", [w])
        check("untagged -> READ, never an alert", d["triage"].category == 9 and saved == [w])

        many = [f"https://example.com/m/{uuid.uuid4().hex}" for _ in range(router._MAX_MATTER_SAVES_PER_EMAIL + 5)]
        run("[RADAR:READ] runaway producer", many)
        check(f"Matter saves capped at {router._MAX_MATTER_SAVES_PER_EMAIL} per email",
              len(saved) == router._MAX_MATTER_SAVES_PER_EMAIL, f"saved {len(saved)}")
    finally:
        settings.matter_api_key = original_key


if __name__ == "__main__":
    pure()
    extraction()
    db = firestore.Client(project=settings.gcp_project_id, database=settings.firestore_database)
    # Two separate throwaway namespaces — the delivery checks need an empty window
    # and seen-set — and each is deleted whether or not its checks pass.
    for stage in (storage, delivery):
        with_test_storage()
        try:
            stage(db)
        finally:
            cleanup(db)
    print(f"\n{'ALL CHECKS PASSED' if not failures else f'{len(failures)} FAILED: ' + ', '.join(failures)}")
    sys.exit(1 if failures else 0)
