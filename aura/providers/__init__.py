"""Multi-source provider orchestration, resolution/AR filtering, and download helpers."""

from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path
from typing import Iterable

import aiohttp
from PIL import Image

from aura.config import AuraConfig
from aura.db import AuraDB
from aura.providers.base import USER_AGENT, Candidate, WallpaperProvider
from aura.providers.local import LocalFolderProvider
from aura.providers.nasa import NasaProvider
from aura.providers.openverse import OpenverseProvider
from aura.providers.pexels import PexelsProvider
from aura.providers.pixabay import PixabayProvider
from aura.providers.unsplash import UnsplashProvider
from aura.providers.wallhaven import WallhavenProvider
from aura.providers.wikimedia import WikimediaProvider
from aura.secrets import SecretStore

LOG = logging.getLogger(__name__)


def build_providers(config: AuraConfig) -> dict[str, WallpaperProvider]:
    """Instantiate all supported wallpaper provider adapters."""
    return {
        "wallhaven": WallhavenProvider(),
        "openverse": OpenverseProvider(),
        "nasa": NasaProvider(),
        "unsplash": UnsplashProvider(),
        "pexels": PexelsProvider(),
        "pixabay": PixabayProvider(),
        "wikimedia": WikimediaProvider(),
        "local": LocalFolderProvider(config.local_wallpaper_dirs),
    }


def candidate_matches_display(
    cand: Candidate,
    *,
    display_w: int,
    display_h: int,
) -> bool:
    """Filter out low-resolution or non-landscape portrait candidates before downloading."""
    min_w = max(1600, int(display_w * 0.75))
    min_h = max(900, int(display_h * 0.75))
    if cand.width > 0 and cand.height > 0:
        if cand.width < min_w or cand.height < min_h:
            return False
        display_ar = display_w / max(1, display_h)
        cand_ar = cand.width / cand.height
        min_ar = max(1.15, display_ar * 0.70)
        max_ar = max(2.40, display_ar * 1.35)
        if cand_ar < min_ar or cand_ar > max_ar:
            return False
    return True


class ProviderManager:
    """Parallel fan-out query manager across enabled wallpaper providers."""

    def __init__(
        self,
        config: AuraConfig,
        secrets: SecretStore,
        *,
        display_w: int = 2560,
        display_h: int = 1600,
    ) -> None:
        self.config = config
        self.secrets = secrets
        self.display_w = display_w
        self.display_h = display_h
        self.providers = build_providers(config)

    def refresh_config(self, config: AuraConfig) -> None:
        self.config = config
        self.providers["local"] = LocalFolderProvider(config.local_wallpaper_dirs)

    def provider_status(self) -> list[dict[str, object]]:
        """Report availability and key status for every provider."""
        statuses: list[dict[str, object]] = []
        enabled = set(self.config.enabled_providers)
        for name, prov in self.providers.items():
            key = self.secrets.get_key(name) if prov.requires_key or name in ("wallhaven",) else None
            statuses.append(
                {
                    "name": name,
                    "enabled": name in enabled,
                    "requires_key": prov.requires_key,
                    "has_key": bool(key),
                    "active": (name in enabled) and (not prov.requires_key or bool(key)),
                }
            )
        return statuses

    async def search_all(
        self,
        session: aiohttp.ClientSession,
        queries: Iterable[str],
        *,
        solar_phase: str,
        db: AuraDB | None = None,
        exclude_seen: bool = False,
        page: int = 1,
        limit_per_provider: int = 14,
    ) -> list[Candidate]:
        """Fan out search queries across active providers and return filtered candidates."""
        query_list = [q.strip() for q in queries if q and q.strip()]
        if not query_list:
            query_list = ["scenic landscape"]

        min_w = max(1600, int(self.display_w * 0.75))
        min_h = max(900, int(self.display_h * 0.75))

        tasks = []
        active_names = [
            name
            for name in self.config.enabled_providers
            if name in self.providers
        ]

        # Distribute multiple phase queries across providers to broaden diversity
        for idx, name in enumerate(active_names):
            prov = self.providers[name]
            api_key = self.secrets.get_key(name)
            if prov.requires_key and not api_key:
                continue
            q = query_list[idx % len(query_list)]
            tasks.append(
                self._safe_search(
                    prov,
                    session,
                    q,
                    min_width=min_w,
                    min_height=min_h,
                    solar_phase=solar_phase,
                    api_key=api_key,
                    page=page,
                    limit=limit_per_provider,
                )
            )

        # Also run a second query on wallhaven/openverse if multiple queries exist
        if len(query_list) > 1:
            for extra_name in ("wallhaven", "openverse"):
                if extra_name in active_names:
                    prov = self.providers[extra_name]
                    tasks.append(
                        self._safe_search(
                            prov,
                            session,
                            query_list[1],
                            min_width=min_w,
                            min_height=min_h,
                            solar_phase=solar_phase,
                            api_key=self.secrets.get_key(extra_name),
                            page=page,
                            limit=limit_per_provider,
                        )
                    )

        results = await asyncio.gather(*tasks, return_exceptions=True)
        seen_keys: set[tuple[str, str]] = set()
        by_source: dict[str, list[Candidate]] = {}

        for batch in results:
            if not isinstance(batch, list):
                continue
            for cand in batch:
                key = (cand.source, cand.external_id)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                if not candidate_matches_display(
                    cand, display_w=self.display_w, display_h=self.display_h
                ):
                    continue
                if db is not None:
                    if db.is_external_banned(cand.source, cand.external_id):
                        continue
                    if exclude_seen and db.is_external_seen(cand.source, cand.external_id):
                        continue
                by_source.setdefault(cand.source, []).append(cand)

        # Interleave round-robin across providers so no single site dominates top N
        interleaved: list[Candidate] = []
        buckets = list(by_source.values())
        max_len = max((len(b) for b in buckets), default=0)
        for i in range(max_len):
            for bucket in buckets:
                if i < len(bucket):
                    interleaved.append(bucket[i])

        return interleaved

    @staticmethod
    async def _safe_search(
        prov: WallpaperProvider,
        session: aiohttp.ClientSession,
        query: str,
        **kwargs,
    ) -> list[Candidate]:
        try:
            return await prov.search(session, query, **kwargs)
        except Exception as exc:
            LOG.debug("Provider %s query '%s' failed: %s", prov.name, query, exc)
            return []

    async def download_image(
        self,
        session: aiohttp.ClientSession,
        url: str,
        dest_path: Path,
        *,
        candidate: Candidate | None = None,
    ) -> Path | None:
        """Download or copy an image URL into dest_path and verify it is a valid image."""
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")

        try:
            if url.startswith("file://"):
                src = Path(url.removeprefix("file://"))
                if not src.exists():
                    return None
                shutil.copy2(src, tmp_path)
            else:
                if candidate is not None and candidate.source in self.providers:
                    prov = self.providers[candidate.source]
                    await prov.on_download(
                        session,
                        candidate,
                        api_key=self.secrets.get_key(candidate.source),
                    )
                async with session.get(
                    url,
                    headers={"User-Agent": USER_AGENT},
                    timeout=aiohttp.ClientTimeout(total=25),
                ) as resp:
                    if resp.status != 200:
                        return None
                    data = await resp.read()
                if len(data) < 4096:
                    return None
                tmp_path.write_bytes(data)

            # Verify valid image container & readable dimensions
            with Image.open(tmp_path) as im:
                im.verify()
            tmp_path.replace(dest_path)
            return dest_path
        except Exception as exc:
            LOG.debug("Failed downloading %s: %s", url, exc)
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            return None
