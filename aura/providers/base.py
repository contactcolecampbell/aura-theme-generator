"""Base types and provider interface for multi-source wallpaper fetching."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import aiohttp

USER_AGENT = "AuraWallpaper/0.1 (Linux KDE Plasma; local-desktop-client)"


@dataclass
class Candidate:
    """Normalized wallpaper candidate returned by any provider adapter."""

    source: str
    external_id: str
    title: str
    author: str
    author_url: str
    source_url: str
    license_name: str
    url_full: str
    url_thumb: str
    width: int
    height: int
    tags: list[str] = field(default_factory=list)
    avg_color_hex: str = ""
    download_ping_url: str = ""


class WallpaperProvider(ABC):
    """Abstract wallpaper source adapter."""

    name: str = "base"
    requires_key: bool = False

    @abstractmethod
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
        """Query the upstream source and return normalized candidates."""

    async def on_download(
        self,
        session: aiohttp.ClientSession,
        candidate: Candidate,
        *,
        api_key: str | None = None,
    ) -> None:
        """Optional hook called right when a candidate is selected for full download."""
        return None
