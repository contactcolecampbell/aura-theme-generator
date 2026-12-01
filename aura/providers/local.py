"""Local directory wallpaper provider."""

from __future__ import annotations

import hashlib
from pathlib import Path

import aiohttp
from PIL import Image

from aura.providers.base import Candidate, WallpaperProvider

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


class LocalFolderProvider(WallpaperProvider):
    """Scan user-configured local wallpaper directories."""

    name = "local"
    requires_key = False

    def __init__(self, directories: list[str] | None = None) -> None:
        self.directories = directories or ["~/Pictures/Wallpapers"]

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
        limit: int = 24,
    ) -> list[Candidate]:
        tokens = [t.lower() for t in query.split() if len(t) >= 3]
        matches: list[Candidate] = []
        fallback: list[Candidate] = []

        for raw_dir in self.directories:
            base = Path(raw_dir).expanduser()
            if not base.exists() or not base.is_dir():
                continue
            for img_path in sorted(base.rglob("*")):
                if not img_path.is_file() or img_path.suffix.lower() not in IMAGE_EXTS:
                    continue
                try:
                    with Image.open(img_path) as im:
                        w, h = im.size
                except Exception:
                    continue
                if w < min_width or h < min_height or h <= 0:
                    continue
                ar = w / h
                if ar < 1.15:
                    continue
                rel = str(img_path.relative_to(base))
                haystack = rel.lower()
                ext_id = hashlib.sha1(str(img_path.resolve()).encode("utf-8")).hexdigest()[:16]
                cand = Candidate(
                    source=self.name,
                    external_id=ext_id,
                    title=img_path.stem.replace("_", " ").replace("-", " "),
                    author="Local Collection",
                    author_url="",
                    source_url=f"file://{img_path.resolve()}",
                    license_name="Local",
                    url_full=f"file://{img_path.resolve()}",
                    url_thumb=f"file://{img_path.resolve()}",
                    width=w,
                    height=h,
                    tags=[p.lower() for p in img_path.parts[-3:]],
                )
                if not tokens or any(tok in haystack for tok in tokens):
                    matches.append(cand)
                else:
                    fallback.append(cand)
                if len(matches) >= limit:
                    return matches[:limit]

        combined = matches if matches else fallback
        start = max(0, (page - 1) * limit)
        return combined[start : start + limit]
