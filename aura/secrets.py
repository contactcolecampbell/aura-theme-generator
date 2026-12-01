"""Secret storage for optional wallpaper provider API keys via KWallet/SecretService."""

from __future__ import annotations

import logging
import os
from typing import Iterable

LOG = logging.getLogger(__name__)

APPLICATION_ID = "aura-wallpaper"
OPTIONAL_KEY_PROVIDERS = ("unsplash", "pexels", "pixabay", "wallhaven", "nasa")
KEYLESS_PROVIDERS = ("wallhaven", "openverse", "nasa", "wikimedia", "local")


class SecretStore:
    """Store and retrieve optional API keys via SecretService (KWallet) with env fallback."""

    def __init__(self, allow_keyring: bool = True) -> None:
        self._allow_keyring = allow_keyring

    @staticmethod
    def _env_var_name(provider: str) -> str:
        clean = "".join(ch if ch.isalnum() else "_" for ch in provider.upper())
        return f"AURA_{clean}_API_KEY"

    def _open_collection(self):
        if not self._allow_keyring:
            return None
        try:
            import secretstorage  # type: ignore

            conn = secretstorage.dbus_init()
            collection = secretstorage.get_default_collection(conn)
            if collection.is_locked():
                collection.unlock()
            if collection.is_locked():
                return None
            return collection
        except Exception as exc:
            LOG.debug("SecretService unavailable (%s); falling back to env", exc)
            return None

    def get_key(self, provider: str) -> str | None:
        """Retrieve API key for provider from environment override or SecretService."""
        norm = provider.strip().lower()
        env_val = os.environ.get(self._env_var_name(norm), "").strip()
        if env_val:
            return env_val

        collection = self._open_collection()
        if collection is None:
            return None
        try:
            items = list(
                collection.search_items(
                    {"application": APPLICATION_ID, "provider": norm}
                )
            )
            if not items:
                return None
            secret = items[0].get_secret()
            decoded = secret.decode("utf-8").strip() if isinstance(secret, bytes) else str(secret).strip()
            return decoded or None
        except Exception as exc:
            LOG.debug("Failed reading secret for %s: %s", norm, exc)
            return None

    def set_key(self, provider: str, value: str) -> bool:
        """Save an API key in KWallet / SecretService."""
        norm = provider.strip().lower()
        cleaned = value.strip()
        if not cleaned:
            return self.delete_key(norm)

        collection = self._open_collection()
        if collection is None:
            return False
        try:
            collection.create_item(
                f"Aura Wallpaper ({norm})",
                {"application": APPLICATION_ID, "provider": norm},
                cleaned.encode("utf-8"),
                replace=True,
            )
            return True
        except Exception as exc:
            LOG.warning("Failed storing secret for %s: %s", norm, exc)
            return False

    def delete_key(self, provider: str) -> bool:
        """Delete a stored API key from SecretService."""
        norm = provider.strip().lower()
        collection = self._open_collection()
        if collection is None:
            return False
        try:
            deleted = False
            for item in collection.search_items(
                {"application": APPLICATION_ID, "provider": norm}
            ):
                item.delete()
                deleted = True
            return deleted
        except Exception as exc:
            LOG.warning("Failed deleting secret for %s: %s", norm, exc)
            return False

    def configured_providers(
        self, providers: Iterable[str] = OPTIONAL_KEY_PROVIDERS
    ) -> dict[str, bool]:
        """Return mapping of provider name -> whether an API key is configured."""
        return {p: bool(self.get_key(p)) for p in providers}
