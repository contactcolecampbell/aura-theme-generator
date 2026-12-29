"""Ollama models without a thinking mode still answer when Aura asks for deeper thought."""

from __future__ import annotations

import unittest

from aura.config import AuraConfig
from aura.llm import LLMClient


class FakeResponse:
    def __init__(self, status: int, body: dict | None = None, text: str = "") -> None:
        self.status = status
        self._body = body or {}
        self._text = text

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def json(self, content_type: str | None = None) -> dict:
        return self._body

    async def text(self) -> str:
        return self._text


class FakeOllama:
    """Refuses `think: true` the way Ollama does for a model that cannot think."""

    def __init__(self, can_think: bool) -> None:
        self.can_think = can_think
        self.requests: list[dict] = []

    def post(self, url: str, *, json: dict, timeout: object) -> FakeResponse:
        self.requests.append(dict(json))
        if json["think"] and not self.can_think:
            return FakeResponse(400, text='{"error":"\\"tiny:1b\\" does not support thinking"}')
        return FakeResponse(200, {"message": {"content": '{"ok": true}'}})


class NoSecrets:
    def get_key(self, provider: str) -> None:
        return None


async def call(client: LLMClient, session: FakeOllama, think: bool) -> str:
    return await client._call_ollama(
        session,  # type: ignore[arg-type]
        model="tiny:1b",
        system_prompt="s",
        messages=[{"role": "user", "content": "hello"}],
        image_jpeg_bytes=None,
        temperature=0.2,
        timeout_s=5,
        keep_alive=None,
        think=think,
    )


class OllamaThinking(unittest.IsolatedAsyncioTestCase):
    async def test_model_without_thinking_is_asked_again_without_it(self) -> None:
        client = LLMClient(AuraConfig(), NoSecrets())  # type: ignore[arg-type]
        session = FakeOllama(can_think=False)
        self.assertEqual(await call(client, session, think=True), '{"ok": true}')
        self.assertEqual([r["think"] for r in session.requests], [True, False])
        # remembered: the next request does not waste a round trip
        await call(client, session, think=True)
        self.assertEqual([r["think"] for r in session.requests], [True, False, False])

    async def test_model_with_thinking_is_asked_once(self) -> None:
        client = LLMClient(AuraConfig(), NoSecrets())  # type: ignore[arg-type]
        session = FakeOllama(can_think=True)
        await call(client, session, think=True)
        self.assertEqual([r["think"] for r in session.requests], [True])

    async def test_other_errors_are_still_errors(self) -> None:
        class Broken(FakeOllama):
            def post(self, url: str, *, json: dict, timeout: object) -> FakeResponse:
                self.requests.append(dict(json))
                return FakeResponse(404, text='{"error":"model \\"tiny:1b\\" not found"}')

        client = LLMClient(AuraConfig(), NoSecrets())  # type: ignore[arg-type]
        session = Broken(can_think=True)
        with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
            await call(client, session, think=True)
        self.assertEqual(len(session.requests), 1)


if __name__ == "__main__":
    unittest.main()
