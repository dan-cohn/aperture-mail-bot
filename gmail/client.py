"""
Thin wrapper around the Gmail API v1 service object.
Centralises auth and service construction; avoids re-building per request.
"""
import base64
import html
import logging
import re

from google.cloud import firestore
from googleapiclient.discovery import build

from auth.gmail_auth import get_valid_credentials

logger = logging.getLogger(__name__)

_USER = "me"
# To/Cc/Delivered-To are read for radar routing (radar/router.py): a radar item is
# recognised by its plus-address, which only ever appears in a recipient header.
_METADATA_HEADERS = ["From", "To", "Cc", "Delivered-To", "Subject", "Date"]


def build_gmail_service(db: firestore.Client):
    """Return an authorised Gmail API service object."""
    creds = get_valid_credentials(db)
    # cache_discovery=False avoids a file-system write on Cloud Run
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def get_message(service, message_id: str, fmt: str = "full") -> dict:
    """Fetch a single Gmail message by ID."""
    return (
        service.users()
        .messages()
        .get(userId=_USER, id=message_id, format=fmt)
        .execute()
    )


def get_message_metadata(service, message_id: str) -> dict:
    """
    Fetch From/Subject/Date headers + snippet for a message.
    Much lighter than format=full — avoids downloading the entire body.
    Returns a flat dict ready for triage.
    """
    msg = (
        service.users()
        .messages()
        .get(
            userId=_USER,
            id=message_id,
            format="metadata",
            metadataHeaders=_METADATA_HEADERS,
        )
        .execute()
    )
    headers = {
        h["name"]: h["value"]
        for h in msg.get("payload", {}).get("headers", [])
    }
    return {
        "id": msg["id"],
        "thread_id": msg["threadId"],
        "sender": headers.get("From", "Unknown"),
        "subject": headers.get("Subject", "(no subject)"),
        "date": headers.get("Date", ""),
        "snippet": msg.get("snippet", ""),
        "label_ids": msg.get("labelIds", []),
        # Every recipient header joined, lower-cased — only ever matched against,
        # never displayed, so one flat string is all the router needs.
        "recipients": " ".join(
            headers.get(h, "") for h in ("To", "Cc", "Delivered-To")
        ).lower(),
    }


def get_history(service, start_history_id: str, history_types: list[str] | None = None) -> dict:
    """
    Fetch all Gmail history records since *start_history_id*, handling pagination.
    historyTypes filters to 'messageAdded', 'messageDeleted', etc.
    """
    kwargs: dict = {"userId": _USER, "startHistoryId": start_history_id}
    if history_types:
        kwargs["historyTypes"] = history_types

    all_history: list[dict] = []
    latest_history_id: str = start_history_id

    while True:
        response = service.users().history().list(**kwargs).execute()
        all_history.extend(response.get("history", []))
        latest_history_id = response.get("historyId", latest_history_id)
        page_token = response.get("nextPageToken")
        if not page_token:
            break
        kwargs["pageToken"] = page_token

    return {"history": all_history, "historyId": latest_history_id}


def modify_message(service, message_id: str, add_labels: list[str], remove_labels: list[str]) -> dict:
    """Add/remove label IDs on a message."""
    return (
        service.users()
        .messages()
        .modify(
            userId=_USER,
            id=message_id,
            body={"addLabelIds": add_labels, "removeLabelIds": remove_labels},
        )
        .execute()
    )


def trash_message(service, message_id: str) -> dict:
    """Move a message to Trash."""
    return service.users().messages().trash(userId=_USER, id=message_id).execute()


def get_enriched_snippet(service, message_id: str, max_chars: int = 1200) -> str | None:
    """
    Fetch full body text for pre-triage enrichment on alert-type emails.
    Returns collapsed plain text (up to max_chars), or None on failure.
    """
    try:
        msg = get_message(service, message_id, fmt="full")
        text = _extract_body_text(msg.get("payload", {}))
        if not text:
            return None
        text = re.sub(r"\s+", " ", text).strip()
        return text[:max_chars]
    except Exception as exc:
        logger.warning(f"Body enrichment failed for {message_id}: {exc}")
        return None


_URL_RE = re.compile(r"""https?://[^\s<>"')\]]+""", re.IGNORECASE)

# Gmail rewrites links in mail sent through its API into its own redirector:
#   https://www.google.com/url?q=<real link>&source=gmail&ust=<send time>&sa=E
# Found by the first live radar test (2026-12-11). Left wrapped, every link differs
# per send (ust is a timestamp), so dedupe would never recognise a repeat, and the
# plain-text and HTML parts (&amp; vs &) would count one link as two.
_REDIRECT_HOSTS = {"google.com", "www.google.com"}


def _unwrap(url: str) -> str:
    """The real target of a Google redirect link; any other URL unchanged."""
    from urllib.parse import parse_qs, urlsplit

    parts = urlsplit(url)
    if (parts.hostname or "").lower() in _REDIRECT_HOSTS and parts.path == "/url":
        target = (parse_qs(parts.query).get("q") or [""])[0]
        if target.lower().startswith(("http://", "https://")):
            return target
    return url
_HREF_RE = re.compile(r"""href\s*=\s*["'](https?://[^"']+)["']""", re.IGNORECASE)


def _iter_parts(payload: dict):
    """Yield every leaf MIME part, depth first."""
    parts = payload.get("parts") or []
    if not parts:
        yield payload
        return
    for part in parts:
        yield from _iter_parts(part)


def get_body_urls(service, message_id: str) -> list[str]:
    """
    Every http(s) URL in a message body, in order of appearance, without repeats.

    Reads hrefs out of HTML parts as well as bare URLs out of text: a producer that
    sends HTML with link text ("Read the release notes") would otherwise yield no
    URL at all once tags are stripped, which is what _extract_body_text does.
    Returns [] on failure — callers treat "no URL" as "nothing to dedupe or save".
    """
    try:
        msg = get_message(service, message_id, fmt="full")
    except Exception as exc:
        logger.warning(f"URL extraction failed for {message_id}: {exc}")
        return []

    found: list[str] = []
    for part in _iter_parts(msg.get("payload", {})):
        data = part.get("body", {}).get("data", "")
        if not data:
            continue
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")
        if part.get("mimeType") == "text/html":
            # Entities first: the HTML part spells & as &amp;, and without decoding
            # the same link reads as a different URL than in the text part.
            raw = html.unescape(raw)
            found.extend(_HREF_RE.findall(raw))
        found.extend(_URL_RE.findall(raw))

    seen: set[str] = set()
    ordered: list[str] = []
    for url in found:
        url = _unwrap(url.rstrip(".,;:!?"))  # sentence punctuation is never part of a link
        if url not in seen:
            seen.add(url)
            ordered.append(url)
    return ordered


def get_otp_from_message(service, message_id: str) -> str | None:
    """
    Fetch the full message body and extract a one-time code if present.
    Looks for digits adjacent to keywords like 'code', 'OTP', 'passcode', 'PIN'.
    Returns None if no code is found or on any error.
    """
    try:
        msg = get_message(service, message_id, fmt="full")
        text = _extract_body_text(msg.get("payload", {}))
        if not text:
            return None
        m = re.search(r'(?:code|passcode|otp|pin)[^a-zA-Z\d]*(\d{4,8})\b', text, re.IGNORECASE)
        return m.group(1) if m else None
    except Exception as exc:
        logger.warning(f"OTP extraction failed for {message_id}: {exc}")
        return None


def _extract_body_text(payload: dict) -> str:
    """Recursively extract plain text from a MIME payload, preferring text/plain."""
    parts = payload.get("parts", [])

    if not parts:
        data = payload.get("body", {}).get("data", "")
        if not data:
            return ""
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")
        if payload.get("mimeType") == "text/html":
            # Strip <style>/<script> blocks (including their content) and comments
            # before stripping tags — otherwise CSS rules and conditional-comment
            # markup dominate the text and bury the actual message content.
            raw = re.sub(r"<(style|script)[^>]*>.*?</\1>", " ", raw, flags=re.DOTALL | re.IGNORECASE)
            raw = re.sub(r"<!--.*?-->", " ", raw, flags=re.DOTALL)
            return re.sub(r"<[^>]+>", " ", raw)
        return raw

    # Prefer text/plain parts before recursing into sub-parts
    for part in parts:
        if part.get("mimeType") == "text/plain":
            data = part.get("body", {}).get("data", "")
            if data:
                return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")

    for part in parts:
        text = _extract_body_text(part)
        if text:
            return text

    return ""


def get_or_create_label(service, name: str) -> str:
    """Return the label ID for *name*, creating it if it doesn't exist."""
    existing = service.users().labels().list(userId=_USER).execute().get("labels", [])
    for label in existing:
        if label["name"] == name:
            return label["id"]

    created = (
        service.users()
        .labels()
        .create(
            userId=_USER,
            body={
                "name": name,
                "messageListVisibility": "hide",
                "labelListVisibility": "labelHide",
            },
        )
        .execute()
    )
    return created["id"]
