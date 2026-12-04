"""Optional Spotify Web API client for Aura (OAuth 2.0 PKCE, tokens kept in KWallet).

Only the player, playlist, album and track endpoints are used. Spotify's audio-features and
audio-analysis endpoints are closed to new apps and are never called; mood comes from
:mod:`aura.music` instead. Tokens are never logged or included in error messages.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import logging
import re
import secrets as _stdsecrets
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

import aiohttp

from aura.config import AuraConfig
from aura.secrets import SecretStore

LOG = logging.getLogger(__name__)

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API_BASE = "https://api.spotify.com/v1"
SCOPES = "user-read-playback-state user-read-currently-playing playlist-read-private"
TOKEN_KEY = "spotify_tokens"

_PENDING_TTL_S = 600.0
_PENDING_MAX = 8
_EXPIRY_MARGIN_S = 60.0
_HTTP_TIMEOUT_S = 10.0
_SAMPLE_TRACKS = 12
_KINDS = ("playlist", "album", "track")
_ID_RE = re.compile(r"^[A-Za-z0-9]{5,64}$")
_TAG_RE = re.compile(r"<[^>]+>")


def parse_spotify_ref(url_or_uri: str) -> tuple[str, str] | None:
    """Return ``(kind, id)`` for a Spotify playlist/album/track URL or URI, else None."""
    text = str(url_or_uri or "").strip()
    if not text:
        return None
    if text.lower().startswith("spotify:"):
        parts = text.split(":")
        if len(parts) == 3 and parts[1].lower() in _KINDS and _ID_RE.match(parts[2]):
            return parts[1].lower(), parts[2]
        return None
    if "://" not in text:
        text = "https://" + text
    try:
        split = urlsplit(text)
        host = (split.hostname or "").lower()
    except ValueError:
        return None
    if split.scheme not in ("http", "https") or host != "open.spotify.com":
        return None
    segments = [s for s in split.path.split("/") if s]
    # Localised share links look like /intl-fr/track/<id>.
    if segments and segments[0].lower().startswith("intl-"):
        segments = segments[1:]
    if len(segments) < 2 or segments[0].lower() not in _KINDS or not _ID_RE.match(segments[1]):
        return None
    return segments[0].lower(), segments[1]


def _error_message(status: int, kind: str = "item") -> str:
    if status == 401:
        return "Spotify sign-in has expired. Reconnect Spotify in Aura's music settings."
    if status == 403:
        return (
            f"Spotify refused access to this {kind} (403). Spotify's API restricts editorial and "
            "algorithmic playlists, and playlists you don't own or collaborate on."
        )
    if status == 404:
        return (
            f"Spotify couldn't find that {kind} (404). Spotify-made playlists such as editorial "
            "mixes are often unavailable through its API."
        )
    if status == 429:
        return "Spotify is rate limiting requests. Try again in a moment."
    if status <= 0:
        return "Couldn't reach Spotify. Check your connection and try again."
    return f"Spotify request failed (HTTP {status})."


def _artist_names(obj: dict[str, Any]) -> str:
    artists = obj.get("artists")
    if not isinstance(artists, list):
        return ""
    return ", ".join(str(a.get("name")) for a in artists if isinstance(a, dict) and a.get("name"))


def _first_image(obj: Any) -> str:
    images = obj.get("images") if isinstance(obj, dict) else None
    if isinstance(images, list):
        for image in images:
            if isinstance(image, dict) and image.get("url"):
                return str(image["url"])
    return ""


def _track_line(track: Any) -> str:
    if not isinstance(track, dict) or not track.get("name"):
        return ""
    if str(track.get("type") or "track") != "track":
        return ""
    artist = _artist_names(track)
    return f"{track['name']} — {artist}" if artist else str(track["name"])


class SpotifyClient:
    """Minimal async Spotify Web API client using the PKCE flow (no client secret)."""

    def __init__(self, config: AuraConfig, secrets: SecretStore) -> None:
        self.config = config
        self.secrets = secrets
        self.last_error = ""
        self._pending: dict[str, tuple[str, float, str, str]] = {}
        self._refresh_lock = asyncio.Lock()
        self._backoff_until = 0.0
        self._epoch = 0

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.config.api_port}/api/music/spotify/callback"

    # ---- Token storage ----

    def _load_tokens(self) -> dict[str, Any]:
        try:
            raw = self.secrets.get_key(TOKEN_KEY)
            parsed = json.loads(raw) if raw else {}
        except Exception as exc:  # keyring unavailable or corrupt entry
            LOG.debug("Spotify token lookup failed: %s", type(exc).__name__)
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _store_tokens(self, body: dict[str, Any], client_id: str, previous: dict[str, Any]) -> bool:
        try:
            expires_in = float(body.get("expires_in") or 3600)
        except (TypeError, ValueError):
            expires_in = 3600.0
        tokens = {
            "access_token": str(body.get("access_token") or ""),
            "refresh_token": str(body.get("refresh_token") or previous.get("refresh_token") or ""),
            "expires_at": time.time() + expires_in,
            "scope": str(body.get("scope") or previous.get("scope") or SCOPES),
            "client_id": client_id,
        }
        try:
            return bool(self.secrets.set_key(TOKEN_KEY, json.dumps(tokens)))
        except Exception as exc:
            LOG.warning("Could not store Spotify tokens: %s", type(exc).__name__)
            return False

    def is_connected(self) -> bool:
        tokens = self._load_tokens()
        if tokens.get("refresh_token"):
            return True
        return bool(tokens.get("access_token")) and float(tokens.get("expires_at") or 0) > time.time()

    def disconnect(self) -> bool:
        """Forget stored tokens and pending sign-ins. True when no tokens remain."""
        self._epoch += 1
        self._pending.clear()
        self.last_error = ""
        try:
            deleted = bool(self.secrets.delete_key(TOKEN_KEY))
        except Exception as exc:
            LOG.warning("Could not delete Spotify tokens: %s", type(exc).__name__)
            return False
        return deleted or not self._load_tokens()

    # ---- OAuth (PKCE) ----

    def _prune_pending(self) -> None:
        cutoff = time.time() - _PENDING_TTL_S
        for state in [s for s, item in self._pending.items() if item[1] < cutoff]:
            self._pending.pop(state, None)
        while len(self._pending) >= _PENDING_MAX:
            self._pending.pop(next(iter(self._pending)))

    def create_auth_url(self) -> str:
        """Start a sign-in and return the URL to open, or "" when no client ID is configured."""
        client_id = self.config.spotify_client_id
        if not client_id:
            self.last_error = "Enter your Spotify client ID first."
            return ""
        self._prune_pending()
        verifier = _stdsecrets.token_urlsafe(64)[:128]
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .decode("ascii")
            .rstrip("=")
        )
        state = _stdsecrets.token_urlsafe(24)
        redirect = self.redirect_uri
        self._pending[state] = (verifier, time.time(), client_id, redirect)
        query = urlencode(
            {
                "client_id": client_id,
                "response_type": "code",
                "redirect_uri": redirect,
                "scope": SCOPES,
                "state": state,
                "code_challenge_method": "S256",
                "code_challenge": challenge,
            }
        )
        return f"{AUTH_URL}?{query}"

    async def _token_request(
        self, session: aiohttp.ClientSession, form: dict[str, str]
    ) -> tuple[int, dict[str, Any]]:
        try:
            async with session.post(
                TOKEN_URL,
                data=form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=aiohttp.ClientTimeout(total=_HTTP_TIMEOUT_S),
            ) as resp:
                try:
                    body = await resp.json(content_type=None)
                except (ValueError, aiohttp.ContentTypeError):
                    body = {}
                return resp.status, body if isinstance(body, dict) else {}
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            LOG.debug("Spotify token request failed: %s", type(exc).__name__)
            return 0, {}

    async def exchange_code(
        self, session: aiohttp.ClientSession, code: str, state: str
    ) -> dict[str, Any]:
        """Finish a sign-in started by :meth:`create_auth_url`."""
        self._prune_pending()
        pending = self._pending.pop(str(state or ""), None)
        if pending is None:
            return {"ok": False, "error": "This Spotify sign-in link has expired. Start again."}
        if not str(code or "").strip():
            return {"ok": False, "error": "Spotify did not return an authorisation code."}
        verifier, _, client_id, redirect = pending
        epoch = self._epoch
        status, body = await self._token_request(
            session,
            {
                "grant_type": "authorization_code",
                "code": str(code).strip(),
                "redirect_uri": redirect,
                "client_id": client_id,
                "code_verifier": verifier,
            },
        )
        if self._epoch != epoch:
            return {"ok": False, "error": "Spotify was disconnected during sign-in."}
        if status != 200 or not body.get("access_token"):
            reason = str(body.get("error_description") or body.get("error") or "")[:120]
            message = f"Spotify sign-in failed: {reason}" if reason else _error_message(status)
            return {"ok": False, "error": message}
        if not self._store_tokens(body, client_id, {}):
            return {"ok": False, "error": "Couldn't save the Spotify sign-in to KWallet."}
        self.last_error = ""
        return {"ok": True, "connected": True}

    async def get_valid_access_token(
        self, session: aiohttp.ClientSession, *, force_refresh: bool = False
    ) -> str | None:
        """Return a usable access token, refreshing it when expired."""
        seen = self._load_tokens()
        if not force_refresh and self._fresh(seen):
            return str(seen["access_token"])
        async with self._refresh_lock:
            tokens = self._load_tokens()
            # Someone else may have refreshed while we waited (refresh tokens rotate).
            changed = tokens.get("access_token") != seen.get("access_token")
            if self._fresh(tokens) and (not force_refresh or changed):
                return str(tokens["access_token"])
            refresh = str(tokens.get("refresh_token") or "")
            client_id = str(tokens.get("client_id") or self.config.spotify_client_id)
            if not refresh or not client_id:
                return None
            epoch = self._epoch
            status, body = await self._token_request(
                session,
                {"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id},
            )
            if epoch != self._epoch:  # disconnected while refreshing
                return None
            if status == 200 and body.get("access_token"):
                if not self._store_tokens(body, client_id, tokens):
                    LOG.warning("Refreshed Spotify token could not be saved")
                return str(body["access_token"])
            if status == 400 and str(body.get("error") or "") == "invalid_grant":
                self.disconnect()
                self.last_error = _error_message(401)
            else:
                self.last_error = _error_message(status)
            return None

    @staticmethod
    def _fresh(tokens: dict[str, Any]) -> bool:
        try:
            expires = float(tokens.get("expires_at") or 0)
        except (TypeError, ValueError):
            return False
        return bool(tokens.get("access_token")) and expires - _EXPIRY_MARGIN_S > time.time()

    # ---- API ----

    async def _api_get(
        self, session: aiohttp.ClientSession, path: str
    ) -> tuple[int, dict[str, Any]]:
        """GET an API path. Status 0 means unreachable; 401 also covers "not connected"."""
        if time.time() < self._backoff_until:
            return 429, {}
        token = await self.get_valid_access_token(session)
        for attempt in (0, 1):
            if not token:
                return 401, {}
            try:
                async with session.get(
                    f"{API_BASE}{path}",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=aiohttp.ClientTimeout(total=_HTTP_TIMEOUT_S),
                ) as resp:
                    status = resp.status
                    if status == 429:
                        try:
                            wait = float(resp.headers.get("Retry-After", "30"))
                        except (TypeError, ValueError, AttributeError):
                            wait = 30.0
                        self._backoff_until = time.time() + max(1.0, min(600.0, wait))
                    body: Any = {}
                    if status == 200:
                        try:
                            body = await resp.json(content_type=None)
                        except (ValueError, aiohttp.ContentTypeError):
                            body = {}
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                LOG.debug("Spotify API request failed: %s", type(exc).__name__)
                return 0, {}
            if status == 401 and attempt == 0:
                token = await self.get_valid_access_token(session, force_refresh=True)
                continue
            return status, body if isinstance(body, dict) else {}
        return 401, {}

    async def get_current_playback(
        self, session: aiohttp.ClientSession
    ) -> dict[str, Any] | None:
        """Return the account's current playback (any device), or None.

        On failure ``last_error`` holds a user-facing explanation.
        """
        if not self.is_connected():
            return None
        status, body = await self._api_get(session, "/me/player")
        if status == 204:
            self.last_error = ""
            return None
        if status != 200 or not isinstance(body.get("item"), dict):
            alt_status, alt = await self._api_get(session, "/me/player/currently-playing")
            if alt_status == 200 and alt:
                status, body = alt_status, {**body, **alt}
            elif status != 200:
                self.last_error = "" if alt_status == 204 else _error_message(status, "playback")
                return None
        self.last_error = ""
        item = body.get("item") if isinstance(body.get("item"), dict) else {}
        album = item.get("album") if isinstance(item.get("album"), dict) else {}
        context = body.get("context") if isinstance(body.get("context"), dict) else {}
        device = body.get("device") if isinstance(body.get("device"), dict) else {}
        return {
            "is_playing": bool(body.get("is_playing")),
            "type": str(body.get("currently_playing_type") or item.get("type") or ""),
            "track_id": str(item.get("id") or ""),
            "uri": str(item.get("uri") or ""),
            "title": str(item.get("name") or ""),
            "artist": _artist_names(item),
            "album": str(album.get("name") or ""),
            "art_url": _first_image(album),
            "length_s": float(item.get("duration_ms") or 0) / 1000.0,
            "progress_s": float(body.get("progress_ms") or 0) / 1000.0,
            "context_type": str(context.get("type") or ""),
            "context_uri": str(context.get("uri") or ""),
            "device_name": str(device.get("name") or ""),
            "device_type": str(device.get("type") or ""),
        }

    async def fetch_seed_metadata(
        self, session: aiohttp.ClientSession, url_or_uri: str
    ) -> dict[str, Any]:
        """Describe a playlist, album or track so a theme can be seeded from it."""
        ref = parse_spotify_ref(url_or_uri)
        if ref is None:
            return {"ok": False, "error": "Paste a Spotify playlist, album or track link."}
        kind, item_id = ref
        if not self.is_connected():
            return {"ok": False, "error": "Connect Spotify first to read links from it."}
        status, body = await self._api_get(session, f"/{kind}s/{item_id}")
        if status != 200 or not body:
            return {"ok": False, "error": _error_message(status, kind), "status": status}

        title = str(body.get("name") or "")
        description = ""
        samples: list[str] = []
        art_url = _first_image(body)
        if kind == "playlist":
            owner = body.get("owner") if isinstance(body.get("owner"), dict) else {}
            owner_name = str(owner.get("display_name") or "")
            subtitle = f"Playlist · {owner_name}" if owner_name else "Playlist"
            description = html.unescape(_TAG_RE.sub("", str(body.get("description") or "")))
            # Spotify has used both "tracks"/"track" and "items"/"item" for playlist contents.
            listing = body.get("items") if isinstance(body.get("items"), dict) else body.get("tracks")
            entries = listing.get("items") if isinstance(listing, dict) else None
            for entry in entries if isinstance(entries, list) else []:
                if isinstance(entry, dict):
                    samples.append(_track_line(entry.get("item") or entry.get("track")))
        elif kind == "album":
            artist = _artist_names(body)
            subtitle = f"Album · {artist}" if artist else "Album"
            year = str(body.get("release_date") or "")[:4]
            description = f"Released {year}" if year else ""
            listing = body.get("tracks")
            entries = listing.get("items") if isinstance(listing, dict) else None
            samples = [_track_line(t) for t in (entries if isinstance(entries, list) else [])]
        else:
            album = body.get("album") if isinstance(body.get("album"), dict) else {}
            artist = _artist_names(body)
            subtitle = f"Track · {artist}" if artist else "Track"
            description = f"From {album['name']}" if album.get("name") else ""
            samples = [_track_line(body)]
            art_url = _first_image(album)

        return {
            "ok": True,
            "source_type": kind,
            "uri": f"spotify:{kind}:{item_id}",
            "title": title,
            "subtitle": subtitle,
            "description": " ".join(description.split())[:400],
            "sample_tracks": [s for s in samples if s][:_SAMPLE_TRACKS],
            "art_url": art_url,
        }
