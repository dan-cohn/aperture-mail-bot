import logging

import httpx
from datetime import datetime, timedelta, timezone

_BASE_URL = "https://api.getmatter.com/public/v1"

logger = logging.getLogger(__name__)


class MatterClient:
    def __init__(self, api_key: str):
        self._headers = {"Authorization": f"Bearer {api_key}"}

    async def get_queue_items(self) -> list[dict]:
        """Return all queue items sorted by updated_at descending (most recent first)."""
        items: list[dict] = []
        cursor: str | None = None
        async with httpx.AsyncClient(timeout=15.0) as client:
            while True:
                params: dict = {"status": "queue", "order": "updated", "limit": 100}
                if cursor:
                    params["cursor"] = cursor
                resp = await client.get(
                    f"{_BASE_URL}/items",
                    headers=self._headers,
                    params=params,
                )
                resp.raise_for_status()
                data = resp.json()
                items.extend(data.get("results", []))
                if not data.get("has_more"):
                    break
                cursor = data.get("next_cursor")
        return items

    async def get_reading_seconds_last_7_days(self) -> int:
        """Sum seconds_read across all sessions in the past 7 days."""
        since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        total = 0
        cursor: str | None = None
        async with httpx.AsyncClient(timeout=15.0) as client:
            while True:
                params: dict = {"since": since, "limit": 100}
                if cursor:
                    params["cursor"] = cursor
                resp = await client.get(
                    f"{_BASE_URL}/reading_sessions",
                    headers=self._headers,
                    params=params,
                )
                resp.raise_for_status()
                data = resp.json()
                for session in data.get("results", []):
                    total += session.get("seconds_read", 0)
                if not data.get("has_more"):
                    break
                cursor = data.get("next_cursor")
        return total

    async def save_url(self, url: str) -> str | None:
        """
        Add a URL to the reading queue. Returns the new item's id, or None on failure.

        POST /items is not in any public Matter documentation. It was found by probing
        (OPTIONS /items advertises POST; an empty body answers 422 "The url field is
        required.") and proven end to end on 2026-12-11: 201, Matter fetched the title
        itself, and the test item was then deleted (DELETE /items/{id} -> 204). Being
        undocumented, it can change without notice, so this never raises: a failed
        save must not stop a radar item from being labelled and delivered.
        """
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    f"{_BASE_URL}/items",
                    headers=self._headers,
                    json={"url": url},
                )
            if resp.status_code not in (200, 201):
                logger.warning(f"Matter save failed ({resp.status_code}) for {url}: {resp.text[:200]}")
                return None
            return resp.json().get("id")
        except Exception as exc:
            logger.warning(f"Matter save failed for {url}: {exc}")
            return None
