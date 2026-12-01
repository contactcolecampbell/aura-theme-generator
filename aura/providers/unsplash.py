"""Unsplash wallpaper provider (optional free API key via KWallet)."""

from __future__ import annotations

import logging
from typing import Any

import aiohttp

from aura.providers.base import USER_AGENT, Candidate, WallpaperProvider

LOG = logging.getLogger(__name__)


class UnsplashProvider(WallpaperProvider):
    """Fetch editorial landscape photos from Unsplash when an access key is configured."""

    name = "unsplash"
    requires_key = True

    async def search(
        self,
        session: aiohttp.ClientSession,
        query: str,
        *,
        min_width: int,
        min_height: int,
        solar_phase: str,
        color_hex: str | None = None,
        api_key: str | None = None,
        page: int = 1,
        limit: int = 18,
    ) -> list[Candidate]:
        if not api_key:
            return []
        params: dict[str, Any] = {
            "query": query,
            "orientation": "landscape",
            "content_filter": "high",
            "page": max(1, page),
            "per_page": min(25, max(1, limit)),
        }
        headers = {
            "User-Agent": USER_AGENT,
            "Authorization": f"Client-ID {api_key}",
            "Accept-Version": "v1",
        }
        async with session.get(
            "https://api.unsplash.com/search/photos",
            params=params,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                LOG.debug("Unsplash returned HTTP %s", resp.status)
                return []
            payload = await resp.json(content_type=None)

        out: list[Candidate] = []
        for item in payload.get("results") or []:
            w = int(item.get("width") or 0)
            h = int(item.get("height") or 0)
            if w and h and (w < min_width or h < min_height):
                continue
            urls = item.get("urls") or {}
            raw_url = str(urls.get("raw") or "")
            full_url = (
                f"{raw_url}&w={max(2560, min_width)}&fit=max&q=88&fm=jpg"
                if raw_url
                else str(urls.get("full") or "")
            )
            thumb_url = str(urls.get("small") or urls.get("thumb") or full_url)
            if not full_url:
                continue
            user = item.get("user") or {}
            links = item.get("links") or {}
            user_links = user.get("links") or {}
            tags = [
                str(t.get("title") or "")
                for t in (item.get("tags") or [])
                if isinstance(t, dict)
            ]
            out.append(
                Candidate(
                    source=self.name,
                    external_id=str(item.get("id") or ""),
                    title=str(
                        item.get("description")
                        or item.get("alt_description")
                        or "Unsplash Photo"
                    )[:120],
                    author=str(user.get("name") or user.get("username") or "Unsplash"),
                    author_url=str(user_links.get("html") or ""),
                    source_url=str(links.get("html") or ""),
                    license_name="Unsplash License",
                    url_full=full_url,
                    url_thumb=thumb_url,
                    width=w,
                    height=h,
                    tags=[t for t in tags if t],
                    avg_color_hex=str(item.get("color") or ""),
                    download_ping_url=str(links.get("download_location") or ""),
                )
            )
        return out

    async def on_download(
        self,
        session: aiohttp.ClientSession,
        candidate: Candidate,
        *,
        api_key: str | None = None,
    ) -> None:
        """Notify Unsplash download_location endpoint per Unsplash API guidelines."""
        if not candidate.download_ping_url or not api_key:
            return
        try:
            async with session.get(
                candidate.download_ping_url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Authorization": f"Client-ID {api_key}",
                },
                timeout=aiohttp.ClientTimeout(total=5),
            ):
                pass
        except Exception:
            pass
