"""NASA Image and Video Library provider (keyless, Public Domain)."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import aiohttp

from aura.providers.base import USER_AGENT, Candidate, WallpaperProvider

LOG = logging.getLogger(__name__)

_SPACE_KEYWORDS = frozenset(
    {
        "space",
        "nebula",
        "galaxy",
        "galaxies",
        "star",
        "stars",
        "moon",
        "planet",
        "planets",
        "cosmos",
        "aurora",
        "earth",
        "orbit",
        "astronomy",
        "rocket",
        "universe",
        "milky",
        "eclipse",
        "mars",
        "saturn",
        "jupiter",
        "nasa",
        "comet",
        "solar",
        "astronaut",
    }
)


def is_space_related_query(query: str) -> bool:
    """Return True only when the query contains a space/astronomy/earth keyword."""
    tokens = set(re.findall(r"[a-zA-Z]+", query.lower()))
    return bool(tokens & _SPACE_KEYWORDS)


class NasaProvider(WallpaperProvider):
    """Fetch public-domain astronomy, earth, and atmospheric imagery from NASA."""

    name = "nasa"
    requires_key = False

    async def _resolve_collection(
        self, session: aiohttp.ClientSession, collection_url: str
    ) -> str:
        if not collection_url:
            return ""
        try:
            async with session.get(
                collection_url,
                headers={"User-Agent": USER_AGENT},
                timeout=aiohttp.ClientTimeout(total=6),
            ) as resp:
                if resp.status != 200:
                    return ""
                urls = await resp.json(content_type=None)
            if not isinstance(urls, list):
                return ""
            for suffix in ("~large.jpg", "~orig.jpg", "~medium.jpg", "~large.png"):
                for u in urls:
                    if isinstance(u, str) and u.lower().endswith(suffix):
                        return u
            for u in urls:
                if isinstance(u, str) and u.lower().endswith((".jpg", ".jpeg", ".png")):
                    return u
        except Exception:
            return ""
        return ""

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
        limit: int = 10,
    ) -> list[Candidate]:
        if not is_space_related_query(query):
            return []
        params: dict[str, Any] = {
            "q": query,
            "media_type": "image",
            "page": max(1, page),
            "page_size": min(10, max(1, limit)),
        }
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        async with session.get(
            "https://images-api.nasa.gov/search",
            params=params,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                LOG.debug("NASA API returned HTTP %s", resp.status)
                return []
            payload = await resp.json(content_type=None)

        items = ((payload.get("collection") or {}).get("items") or [])[:8]
        collection_urls = [str(it.get("href") or "") for it in items]
        resolved_urls = await asyncio.gather(
            *(self._resolve_collection(session, u) for u in collection_urls),
            return_exceptions=True,
        )

        out: list[Candidate] = []
        for item, resolved in zip(items, resolved_urls):
            if not isinstance(resolved, str) or not resolved:
                continue
            data_list = item.get("data") or []
            meta = data_list[0] if data_list else {}
            nasa_id = str(meta.get("nasa_id") or "")
            if not nasa_id:
                continue
            links = item.get("links") or []
            thumb = ""
            for ln in links:
                if isinstance(ln, dict) and ln.get("rel") == "preview":
                    thumb = str(ln.get("href") or "")
                    break
            keywords = [str(k) for k in (meta.get("keywords") or []) if k]
            out.append(
                Candidate(
                    source=self.name,
                    external_id=nasa_id,
                    title=str(meta.get("title") or nasa_id),
                    author=str(meta.get("photographer") or meta.get("center") or "NASA"),
                    author_url="https://images.nasa.gov",
                    source_url=f"https://images.nasa.gov/details/{nasa_id}",
                    license_name="NASA Public Domain",
                    url_full=resolved,
                    url_thumb=thumb or resolved,
                    width=0,
                    height=0,
                    tags=keywords[:10],
                )
            )
        return out
