"""Pixabay wallpaper provider (optional free API key via KWallet)."""

from __future__ import annotations

import logging
from typing import Any

import aiohttp

from aura.providers.base import USER_AGENT, Candidate, WallpaperProvider

LOG = logging.getLogger(__name__)


class PixabayProvider(WallpaperProvider):
    """Fetch horizontal photography from Pixabay when an API key is configured."""

    name = "pixabay"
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
            "key": api_key,
            "q": query,
            "image_type": "photo",
            "orientation": "horizontal",
            "safesearch": "true",
            "min_width": min_width,
            "min_height": min_height,
            "page": max(1, page),
            "per_page": min(25, max(3, limit)),
        }
        headers = {"User-Agent": USER_AGENT}
        async with session.get(
            "https://pixabay.com/api/",
            params=params,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                LOG.debug("Pixabay returned HTTP %s", resp.status)
                return []
            payload = await resp.json(content_type=None)

        out: list[Candidate] = []
        for item in payload.get("hits") or []:
            url_full = str(item.get("largeImageURL") or item.get("fullHDURL") or "")
            if not url_full:
                continue
            w = int(item.get("imageWidth") or 0)
            h = int(item.get("imageHeight") or 0)
            tags_raw = str(item.get("tags") or "")
            tags = [t.strip() for t in tags_raw.split(",") if t.strip()]
            out.append(
                Candidate(
                    source=self.name,
                    external_id=str(item.get("id") or ""),
                    title=", ".join(tags[:4]) or f"Pixabay {item.get('id')}",
                    author=str(item.get("user") or "Pixabay"),
                    author_url=f"https://pixabay.com/users/{item.get('user_id')}/"
                    if item.get("user_id")
                    else "",
                    source_url=str(item.get("pageURL") or ""),
                    license_name="Pixabay License",
                    url_full=url_full,
                    url_thumb=str(item.get("webformatURL") or item.get("previewURL") or url_full),
                    width=w,
                    height=h,
                    tags=tags,
                )
            )
        return out
