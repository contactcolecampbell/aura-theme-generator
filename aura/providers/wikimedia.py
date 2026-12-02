"""Wikimedia Commons provider (keyless CC/PD with automatic 429 cooldown backoff)."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import aiohttp

from aura.providers.base import Candidate, WallpaperProvider

LOG = logging.getLogger(__name__)

WIKIMEDIA_UA = "AuraWallpaper/0.1 (KDE Plasma desktop client; local use)"
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WIKIMEDIA_NOISE_RE = re.compile(
    r"\b(?:diagram|map|sign|indicazioni|book|infrared|logo|chart|flag|18\d\d|19[0-4]\d)\b",
    re.IGNORECASE,
)


class WikimediaProvider(WallpaperProvider):
    """Fetch CC/PD landscape photographs from Wikimedia Commons with rate-limit backoff."""

    name = "wikimedia"
    requires_key = False

    def __init__(self) -> None:
        self._cooldown_until: float = 0.0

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
        limit: int = 12,
    ) -> list[Candidate]:
        now = time.time()
        if now < self._cooldown_until:
            return []

        short_query = " ".join(query.strip().split()[:4]) or "mountain landscape"
        offset = max(0, (page - 1) * limit)
        params: dict[str, Any] = {
            "action": "query",
            "generator": "search",
            "gsrsearch": f"filetype:bitmap incategory:Quality_images {short_query}",
            "gsrnamespace": 6,
            "gsrlimit": min(12, max(1, limit)),
            "gsroffset": offset,
            "prop": "imageinfo",
            "iiprop": "url|size|extmetadata|mime",
            "iiurlwidth": 3200,
            "format": "json",
        }
        headers = {"User-Agent": WIKIMEDIA_UA, "Accept": "application/json"}
        async with session.get(
            "https://commons.wikimedia.org/w/api.php",
            params=params,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status == 429:
                retry_after = resp.headers.get("Retry-After", "300")
                try:
                    wait_s = max(60.0, float(retry_after))
                except ValueError:
                    wait_s = 300.0
                self._cooldown_until = time.time() + wait_s
                LOG.info("Wikimedia Commons rate-limited (429); backing off %.0fs", wait_s)
                return []
            if resp.status != 200:
                LOG.debug("Wikimedia returned HTTP %s", resp.status)
                return []
            payload = await resp.json(content_type=None)

        pages = ((payload.get("query") or {}).get("pages") or {}).values()
        out: list[Candidate] = []
        for page_obj in pages:
            infos = page_obj.get("imageinfo") or []
            if not infos:
                continue
            info = infos[0]
            mime = str(info.get("mime") or "").lower()
            if mime not in ("image/jpeg", "image/png", "image/webp"):
                continue
            w = int(info.get("width") or 0)
            h = int(info.get("height") or 0)
            if w < min_width or h < min_height:
                continue
            title_raw = str(page_obj.get("title") or "").removeprefix("File:")
            title = title_raw.rsplit(".", 1)[0].replace("_", " ")[:120]
            if _WIKIMEDIA_NOISE_RE.search(title):
                continue
            file_size = int(info.get("size") or 0)
            orig_url = str(info.get("url") or "")
            thumb_url = str(info.get("thumburl") or "")
            if file_size > 10_000_000 and thumb_url:
                url_full = thumb_url
                if w > 3200 and h > 0:
                    h = max(1, round(h * (3200 / w)))
                    w = 3200
            else:
                url_full = orig_url
            if not url_full:
                continue
            extmeta = info.get("extmetadata") or {}
            artist_raw = str((extmeta.get("Artist") or {}).get("value") or "Wikimedia")
            artist = _HTML_TAG_RE.sub("", artist_raw).strip()[:80] or "Wikimedia"
            lic = str((extmeta.get("LicenseShortName") or {}).get("value") or "CC / PD")
            out.append(
                Candidate(
                    source=self.name,
                    external_id=str(page_obj.get("pageid") or url_full),
                    title=title,
                    author=artist,
                    author_url="",
                    source_url=str(info.get("descriptionurl") or url_full),
                    license_name=lic,
                    url_full=url_full,
                    url_thumb=str(info.get("thumburl") or url_full),
                    width=w,
                    height=h,
                    tags=[t for t in query.split()[:5]],
                )
            )
        return out
