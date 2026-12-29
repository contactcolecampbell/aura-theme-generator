"""Reading API keys must never open a wallet dialog or wait for one.

Found on a clean test machine (2026-12-29): a new account has no wallet, asking for the default
one made KWallet show its "create a new wallet" wizard, and the daemon sat frozen behind it with
no wallpaper, no API and no CLI until someone answered.
"""

from __future__ import annotations

import sys
import threading
import time
import types
import unittest
from unittest import mock

from aura.secrets import SecretStore


class WalletState:
    def __init__(self, *, exists: bool, locked: bool = False) -> None:
        self.exists = exists
        self.locked = locked
        self.items: dict[str, bytes] = {}
        self.connections = 0
        self.created = 0
        self.unlock_calls = 0
        self.unlock_threads: list[str] = []
        self.unlock_gate = threading.Event()  # the person answering the password dialog


class ItemNotFoundException(Exception):
    pass


class FakeItem:
    def __init__(self, state: WalletState, provider: str) -> None:
        self.state, self.provider = state, provider

    def get_secret(self) -> bytes:
        return self.state.items[self.provider]

    def delete(self) -> None:
        self.state.items.pop(self.provider, None)


class FakeCollection:
    def __init__(self, state: WalletState) -> None:
        self.state = state

    def is_locked(self) -> bool:
        return self.state.locked

    def unlock(self) -> None:
        self.state.unlock_calls += 1
        self.state.unlock_threads.append(threading.current_thread().name)
        if self.state.unlock_gate.wait(5):
            self.state.locked = False

    def search_items(self, attrs: dict[str, str]):
        provider = attrs.get("provider")
        names = [provider] if provider else list(self.state.items)
        return [FakeItem(self.state, n) for n in names if n in self.state.items]

    def create_item(self, label, attrs, secret, replace=True) -> None:
        self.state.items[attrs["provider"]] = secret


class FakeConnection:
    def close(self) -> None:
        pass


def fake_secretstorage(state: WalletState) -> dict[str, types.ModuleType]:
    module = types.ModuleType("secretstorage")
    exceptions = types.ModuleType("secretstorage.exceptions")
    exceptions.ItemNotFoundException = ItemNotFoundException

    def dbus_init() -> FakeConnection:
        state.connections += 1
        return FakeConnection()

    def collection(conn) -> FakeCollection:
        if not state.exists:
            raise ItemNotFoundException("no default collection")
        return FakeCollection(state)

    def get_default_collection(conn) -> FakeCollection:
        if not state.exists:
            state.created += 1  # the real call opens the "create a new wallet" wizard here
            state.exists = True
        return FakeCollection(state)

    module.dbus_init = dbus_init
    module.Collection = collection
    module.get_default_collection = get_default_collection
    module.exceptions = exceptions
    return {"secretstorage": module, "secretstorage.exceptions": exceptions}


class WalletCase(unittest.TestCase):
    def use(self, state: WalletState) -> SecretStore:
        patcher = mock.patch.dict(sys.modules, fake_secretstorage(state))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(state.unlock_gate.set)
        return SecretStore()


class ReadingNeverAsks(WalletCase):
    def test_new_account_without_a_wallet_gets_no_wizard(self) -> None:
        state = WalletState(exists=False)
        store = self.use(state)
        self.assertIsNone(store.get_key("gemini"))
        self.assertEqual(store.configured_providers(["gemini", "pexels"]), {"gemini": False, "pexels": False})
        self.assertEqual(state.created, 0)
        self.assertFalse(state.exists)

    def test_missing_wallet_is_not_asked_about_on_every_read(self) -> None:
        state = WalletState(exists=False)
        store = self.use(state)
        for _ in range(20):
            store.get_key("gemini")
        self.assertEqual(state.connections, 1)

    def test_locked_wallet_answers_at_once_and_unlocks_on_a_side_thread(self) -> None:
        state = WalletState(exists=True, locked=True)
        state.items["gemini"] = b"key-123"
        store = self.use(state)

        started = time.monotonic()
        self.assertIsNone(store.get_key("gemini"))
        self.assertLess(time.monotonic() - started, 1.0)

        # the password dialog is still open: nothing is cached as "no key", nobody is nagged twice
        self.assertIsNone(store.get_key("gemini"))
        self.assertIsNotNone(store._unlock_thread)
        store._unlock_thread.join(0.2)
        self.assertEqual(state.unlock_calls, 1)
        self.assertEqual(state.unlock_threads, ["aura-wallet-unlock"])

        state.unlock_gate.set()  # the person types the password
        store._unlock_thread.join(5)
        self.assertEqual(store.get_key("gemini"), "key-123")

    def test_cancelled_unlock_is_not_asked_again(self) -> None:
        state = WalletState(exists=True, locked=True)
        store = self.use(state)
        store.get_key("gemini")
        store._unlock_thread.join(0.1)
        store._unavailable_until = 0.0
        store.get_key("gemini")
        store.get_key("pexels")
        self.assertEqual(state.unlock_calls, 1)

    def test_unlocked_wallet_reads_and_caches(self) -> None:
        state = WalletState(exists=True)
        state.items["pexels"] = b" abc "
        store = self.use(state)
        self.assertEqual(store.get_key("pexels"), "abc")
        self.assertEqual(store.get_key("pexels"), "abc")
        self.assertEqual(state.connections, 1)


class SavingMayAsk(WalletCase):
    def test_saving_a_key_creates_the_wallet(self) -> None:
        state = WalletState(exists=False)
        store = self.use(state)
        self.assertIsNone(store.get_key("gemini"))
        self.assertTrue(store.set_key("gemini", "new-key"))
        self.assertEqual(state.created, 1)
        self.assertEqual(store.get_key("gemini"), "new-key")
        # a different key is readable right away too: the "no wallet" answer was dropped
        state.items["pexels"] = b"p"
        self.assertEqual(store.get_key("pexels"), "p")

    def test_saving_unlocks_a_locked_wallet(self) -> None:
        state = WalletState(exists=True, locked=True)
        state.unlock_gate.set()
        store = self.use(state)
        self.assertTrue(store.set_key("openai", "k"))
        self.assertEqual(state.items["openai"], b"k")

    def test_delete_all_keys(self) -> None:
        state = WalletState(exists=True)
        state.items.update({"gemini": b"a", "cloudflare": b"b"})
        store = self.use(state)
        self.assertEqual(store.delete_all_keys(), 2)
        self.assertEqual(state.items, {})


if __name__ == "__main__":
    unittest.main()
