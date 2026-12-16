"""Shelfmark async client for homelees Telegram bot.

Least-privilege design:
- Communicates only with http://shelfmark-proxy:8084 over the isolated arr-bot
  Docker bridge network (no direct qBittorrent / Prowlarr / LAN access).
- Only issues GET /api/releases, POST /api/releases/download, and GET /api/status;
  never issues DELETE calls.
"""
import os
from typing import Any

import httpx

SOURCE_LABELS = {
    "direct_download": "Anna's Archive",
    "libgen": "LibGen",
}


class BookError(Exception):
    pass


def book_author(release: dict[str, Any]) -> str:
    extra = release.get("extra") or {}
    raw = str(extra.get("author") or release.get("author") or "").strip()
    return raw


def book_year(release: dict[str, Any]) -> str:
    extra = release.get("extra") or {}
    raw = str(extra.get("year") or release.get("year") or "").strip()
    return raw


def book_summary(release: dict[str, Any]) -> str:
    parts: list[str] = []
    fmt = str(release.get("format") or "").strip().upper()
    if fmt:
        parts.append(fmt)
    lang = str(release.get("language") or (release.get("extra") or {}).get("language") or "").strip().upper()
    if lang:
        parts.append(lang)
    size = str(release.get("size") or "").strip()
    if size:
        parts.append(size)
    return " · ".join(parts) or "?"


def book_button_label(num: int, release: dict[str, Any]) -> str:
    title = str(release.get("title") or "?").strip()
    summary = book_summary(release)
    # Keep button label concise and readable on mobile (Telegram truncates ~60 chars)
    suffix = f" ({summary})"
    max_title = max(12, 58 - len(f"{num}. ") - len(suffix))
    if len(title) > max_title:
        title = title[: max_title - 1].rstrip() + "…"
    return f"{num}. {title}{suffix}"


class BookClient:
    def __init__(self) -> None:
        self.base_url = os.environ.get("SHELFMARK_URL", "http://shelfmark-proxy:8084").rstrip("/")
        self.api_key = os.environ.get("SHELFMARK_API_KEY", "").strip()

    @property
    def ready(self) -> bool:
        return bool(self.base_url and self.api_key)

    async def _req(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> Any:
        if not self.api_key:
            raise BookError("Shelfmark API key not configured.")
        url = f"{self.base_url}/{path.lstrip('/')}"
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await c.request(
                    method,
                    url,
                    headers={"X-Api-Key": self.api_key},
                    params=params,
                    json=json_body,
                )
                if r.status_code >= 400:
                    detail = ""
                    try:
                        payload = r.json()
                        if isinstance(payload, dict) and payload.get("error"):
                            detail = str(payload["error"])
                    except Exception:
                        pass
                    if not detail:
                        detail = r.text[:200]
                    raise BookError(f"{method} {path} failed ({r.status_code}): {detail}")
                return r.json() if r.content else None
        except httpx.TimeoutException as e:
            raise BookError("Shelfmark request timed out.") from e
        except httpx.HTTPError as e:
            raise BookError(f"Connection error: {e}") from e

    async def search(
        self,
        query: str,
        source: str = "direct_download",
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        # Cold Anna's Archive search may launch Chromium to solve DDoS-Guard (~30-60s)
        data = await self._req(
            "GET",
            "api/releases",
            params={"source": source, "query": query},
            timeout=120.0,
        )
        releases = (data or {}).get("releases") or []
        return releases[:limit]

    async def download(self, release: dict[str, Any]) -> dict[str, Any]:
        return await self._req(
            "POST",
            "api/releases/download",
            json_body=release,
            timeout=30.0,
        ) or {}

    async def get_status(self) -> dict[str, Any]:
        return await self._req("GET", "api/status", timeout=15.0) or {}

    @staticmethod
    def find_task(status: dict[str, Any], task_id: str) -> tuple[str | None, dict[str, Any] | None]:
        for state in ("complete", "error", "cancelled", "downloading", "resolving", "locating", "queued"):
            bucket = status.get(state)
            if isinstance(bucket, dict) and task_id in bucket:
                return state, bucket[task_id]
        return None, None
