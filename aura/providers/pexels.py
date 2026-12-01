"""Pexels wallpaper provider (optional free API key via KWallet)."""

from __future__ import annotations

import logging
from typing import Any

import aiohttp

from aura.providers.base import USER_AGENT, Candidate, WallpaperProvider

LOG = logging.getLogger(__name__)


class PexelsProvider(WallpaperProvider):
    """Fetch high-resolution landscape photos from Pexels when an API key is configured."""

    name = "pexels"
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
            "size": "large",
            "page": max(1, page),
            "per_page": min(25, max(1, limit)),
        }
        headers = {"User-Agent": USER_AGENT, "Authorization": api_key}
        async with session.get(
            "https://api.pexels.com/v1/search",
            params=params,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                LOG.debug("Pexels returned HTTP %s", resp.status)
                return []
            payload = await resp.json(content_type=None)

        out: list[Candidate] = []
        for item in payload.get("photos") or []:
            w = int(item.get("width") or 0)
            h = int(item.get("height") or 0)
            if w and h and (w < min_width or h < min_height):
                continue
            src = item.get("src") or {}
            url_full = str(src.get("large2x") or src.get("original") or "")
            url_thumb = str(src.get("medium") or src.get("small") or url_full)
            if not url_full:
                continue
            out.append(
                Candidate(
                    source=self.name,
                    external_id=str(item.get("id") or ""),
                    title=str(item.get("alt") or f"Pexels {item.get('id')}")[:120],
                    author=str(item.get("photographer") or "Pexels"),
                    author_url=str(item.get("photographer_url") or ""),
                    source_url=str(item.get("url") or ""),
                    license_name="Pexels License",
                    url_full=url_full,
                    url_thumb=url_thumb,
                    width=w,
                    height=h,
                    tags=[t for t in query.split()[:6]],
                    avg_color_hex=str(item.get("avg_color") or ""),
                )
            )
        return out
