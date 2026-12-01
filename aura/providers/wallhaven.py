"""Wallhaven SFW wallpaper provider (keyless, optional API key)."""

from __future__ import annotations

import logging
from typing import Any

import aiohttp

from aura.providers.base import USER_AGENT, Candidate, WallpaperProvider

LOG = logging.getLogger(__name__)


class WallhavenProvider(WallpaperProvider):
    """Fetch high-resolution landscape wallpapers from Wallhaven SFW API."""

    name = "wallhaven"
    requires_key = False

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
        short_query = " ".join(query.split()[:3])
        params: dict[str, Any] = {
            "q": short_query,
            "categories": "101",  # general + people (avoid anime-only bias unless queried)
            "purity": "100",      # SFW strictly
            "atleast": f"{min_width}x{min_height}",
            "ratios": "16x9,16x10,21x9",
            "sorting": "relevance" if short_query.strip() else "toplist",
            "page": max(1, page),
        }
        if color_hex:
            params["colors"] = color_hex.lstrip("#").lower()
        if api_key:
            params["apikey"] = api_key

        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        async with session.get(
            "https://wallhaven.cc/api/v1/search",
            params=params,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                LOG.debug("Wallhaven returned HTTP %s", resp.status)
                return []
            payload = await resp.json(content_type=None)

        out: list[Candidate] = []
        for item in (payload.get("data") or [])[:limit]:
            path_url = str(item.get("path") or "")
            thumbs = item.get("thumbs") or {}
            thumb_url = str(thumbs.get("large") or thumbs.get("small") or "")
            if not path_url:
                continue
            item_id = str(item.get("id") or "")
            colors = item.get("colors") or []
            out.append(
                Candidate(
                    source=self.name,
                    external_id=item_id,
                    title=f"Wallhaven {item_id}",
                    author="Wallhaven Contributor",
                    author_url=str(item.get("url") or ""),
                    source_url=str(item.get("url") or ""),
                    license_name="Wallhaven Community",
                    url_full=path_url,
                    url_thumb=thumb_url,
                    width=int(item.get("dimension_x") or 0),
                    height=int(item.get("dimension_y") or 0),
                    tags=[str(item.get("category") or "")] + [str(t) for t in query.split()[:4]],
                    avg_color_hex=str(colors[0]) if colors else "",
                )
            )
        return out
