"""Openverse Creative Commons & Public Domain image provider (keyless)."""

from __future__ import annotations

import logging
from typing import Any

import aiohttp

from aura.providers.base import USER_AGENT, Candidate, WallpaperProvider

LOG = logging.getLogger(__name__)


class OpenverseProvider(WallpaperProvider):
    """Fetch CC / Public Domain landscape photography via api.openverse.org."""

    name = "openverse"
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
        params: dict[str, Any] = {
            "q": query,
            "aspect_ratio": "wide",
            "size": "large",
            "license_type": "commercial,modification",
            "mature": "false",
            "page": max(1, page),
            "page_size": min(20, max(1, limit)),
        }
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        async with session.get(
            "https://api.openverse.org/v1/images/",
            params=params,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                LOG.debug("Openverse returned HTTP %s", resp.status)
                return []
            payload = await resp.json(content_type=None)

        out: list[Candidate] = []
        for item in payload.get("results") or []:
            url_full = str(item.get("url") or "")
            if not url_full:
                continue
            w = int(item.get("width") or 0)
            h = int(item.get("height") or 0)
            if w and h and (w < min_width or h < min_height):
                continue
            raw_tags = item.get("tags") or []
            tags = [
                str(t.get("name") if isinstance(t, dict) else t).strip()
                for t in raw_tags
                if t
            ]
            lic = str(item.get("license") or "CC").upper()
            lic_ver = str(item.get("license_version") or "").strip()
            full_lic = f"{lic} {lic_ver}".strip()
            out.append(
                Candidate(
                    source=self.name,
                    external_id=str(item.get("id") or url_full),
                    title=str(item.get("title") or "Openverse Photo"),
                    author=str(item.get("creator") or "Unknown"),
                    author_url=str(item.get("creator_url") or ""),
                    source_url=str(item.get("foreign_landing_url") or url_full),
                    license_name=full_lic,
                    url_full=url_full,
                    url_thumb=str(item.get("thumbnail") or url_full),
                    width=w,
                    height=h,
                    tags=[t for t in tags if t],
                )
            )
        return out
