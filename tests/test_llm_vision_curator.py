"""Unit tests for multi-provider LLM client, 2x2 vision vetting, query hygiene, and curator."""

from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from aura.config import AuraConfig
from aura.curator import run_curator_turn
from aura.intelligence import apply_steer_deterministic, sanitize_search_query
from aura.llm import LLMClient
from aura.secrets import SecretStore
from aura.vision import build_contact_sheet, encode_single_thumbnail, vet_candidates_batch


class _FakeHttpResp:
    def __init__(self, status: int, body: dict | str):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def json(self, content_type=None):
        if isinstance(self._body, dict):
            return self._body
        raise ValueError("not JSON")

    async def text(self) -> str:
        return self._body if isinstance(self._body, str) else json.dumps(self._body)


class _RecordingSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, dict, dict]] = []

    def post(self, url: str, *, json=None, headers=None, **kwargs):
        self.calls.append((url, dict(headers or {}), dict(json or {})))
        return self.handler(url, dict(headers or {}), dict(json or {}))


class TestLLMClientVisionCurator(unittest.TestCase):
    def test_gemini_request_multimodal_and_ollama_fallback(self) -> None:
        cfg = AuraConfig(llm_provider="gemini", ollama_enabled=True)
        self.assertEqual(cfg.llm_gemini_model, "gemini-3-flash-preview")
        secrets = SecretStore(allow_keyring=False)

        with patch.dict(os.environ, {"AURA_GEMINI_API_KEY": "gem-test-key"}, clear=False):
            llm = LLMClient(cfg, secrets)
            st = llm.status()
            self.assertEqual(st["configured_provider"], "gemini")
            self.assertEqual(st["active_provider"], "gemini")
            self.assertTrue(st["has_web_key"])
            self.assertTrue(st["vision_enabled"])

            def _gem_ok(url, headers, payload):
                return _FakeHttpResp(
                    200,
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {"text": '{"hello": "world"}'}
                                    ]
                                }
                            }
                        ]
                    },
                )

            sess = _RecordingSession(_gem_ok)
            parsed, used = asyncio.run(
                llm.chat_json(
                    sess,
                    system_prompt="sys",
                    messages=[{"role": "user", "content": "hi"}],
                    image_jpeg_bytes=b"\xff\xd8\xff\xd9",
                )
            )
            self.assertEqual(used, "gemini")
            self.assertEqual(parsed, {"hello": "world"})
            self.assertEqual(len(sess.calls), 1)
            url, hdrs, body = sess.calls[0]
            self.assertIn("gemini-3-flash-preview:generateContent", url)
            self.assertEqual(hdrs.get("x-goog-api-key"), "gem-test-key")
            self.assertEqual(body["generationConfig"]["thinkingConfig"]["thinkingLevel"], "low")
            parts = body["contents"][-1]["parts"]
            self.assertEqual(parts[-1]["inline_data"]["mime_type"], "image/jpeg")

            # Fallback to local Ollama when Gemini returns HTTP 500
            def _gem_fail_ollama_ok(url, headers, payload):
                if "googleapis.com" in url:
                    return _FakeHttpResp(500, "upstream error")
                return _FakeHttpResp(200, {"message": {"content": '{"fallback": true}'}})

            sess2 = _RecordingSession(_gem_fail_ollama_ok)
            parsed2, used2 = asyncio.run(
                llm.chat_json(
                    sess2,
                    system_prompt="sys",
                    messages=[{"role": "user", "content": "hi"}],
                )
            )
            self.assertEqual(used2, "ollama")
            self.assertEqual(parsed2, {"fallback": True})

    def test_anthropic_and_openai_payloads(self) -> None:
        secrets = SecretStore(allow_keyring=False)
        with patch.dict(
            os.environ,
            {"AURA_ANTHROPIC_API_KEY": "ant-key", "AURA_OPENAI_API_KEY": "oa-key"},
            clear=False,
        ):
            cfg_ant = AuraConfig(llm_provider="anthropic", ollama_enabled=False)
            llm_ant = LLMClient(cfg_ant, secrets)
            sess_ant = _RecordingSession(
                lambda u, h, p: _FakeHttpResp(200, {"content": [{"type": "text", "text": '{"ok": 1}'}]})
            )
            p_ant, prov_ant = asyncio.run(
                llm_ant.chat_json(
                    sess_ant,
                    system_prompt="sys",
                    messages=[{"role": "user", "content": "test"}],
                    image_jpeg_bytes=b"abc",
                )
            )
            self.assertEqual(prov_ant, "anthropic")
            self.assertEqual(p_ant, {"ok": 1})
            self.assertEqual(sess_ant.calls[0][1].get("x-api-key"), "ant-key")

            cfg_oa = AuraConfig(
                llm_provider="openai",
                llm_openai_base_url="https://openrouter.ai/api/v1/",
                ollama_enabled=False,
            )
            llm_oa = LLMClient(cfg_oa, secrets)
            sess_oa = _RecordingSession(
                lambda u, h, p: _FakeHttpResp(
                    200,
                    {"choices": [{"message": {"content": '{"ok": 2}'}}]},
                )
            )
            p_oa, prov_oa = asyncio.run(
                llm_oa.chat_json(
                    sess_oa,
                    system_prompt="sys",
                    messages=[{"role": "user", "content": "test"}],
                    image_jpeg_bytes=b"abc",
                )
            )
            self.assertEqual(prov_oa, "openai")
            self.assertEqual(p_oa, {"ok": 2})
            self.assertEqual(sess_oa.calls[0][0], "https://openrouter.ai/api/v1/chat/completions")

    def test_anthropic_current_model_payload_and_gemini_fallback(self) -> None:
        cfg = AuraConfig(llm_provider="anthropic", ollama_enabled=True)
        self.assertEqual(cfg.llm_anthropic_model, "claude-haiku-5-5")
        keys = {"AURA_ANTHROPIC_API_KEY": "ant-test-key", "AURA_GEMINI_API_KEY": "gem-test-key"}

        with patch.dict(os.environ, keys, clear=False):
            llm = LLMClient(cfg, SecretStore(allow_keyring=False))
            self.assertEqual(
                [c[0] for c in llm.resolve_candidates()], ["anthropic", "gemini", "ollama"]
            )

            def _no_credit_then_gemini(url, headers, payload):
                if "anthropic.com" in url:
                    return _FakeHttpResp(400, "Your credit balance is too low")
                return _FakeHttpResp(
                    200, {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]}
                )

            session = _RecordingSession(_no_credit_then_gemini)
            parsed, provider = asyncio.run(
                llm.chat_json(
                    session,
                    system_prompt="sys",
                    messages=[{"role": "user", "content": "hi"}],
                    thinking="medium",
                )
            )
            self.assertEqual((parsed, provider), ({"ok": True}, "gemini"))
            sent = session.calls[0][2]
            self.assertEqual(sent["model"], "claude-haiku-5-5")
            self.assertEqual(sent["output_config"], {"effort": "medium"})
            self.assertEqual(sent["max_tokens"], 8000)
            self.assertNotIn("temperature", sent)

    def test_contact_sheet_and_vision_vetting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for idx, color in enumerate([(20, 40, 80), (80, 120, 160), (200, 180, 160), (40, 90, 50)]):
                p = Path(tmp) / f"img_{idx}.jpg"
                Image.new("RGB", (640, 400), color).save(p)
                paths.append(p)

            sheet = build_contact_sheet(paths)
            with Image.open(io.BytesIO(sheet)) as opened:
                self.assertEqual(opened.size, (768, 480))
                self.assertEqual(opened.format, "JPEG")

            thumb = encode_single_thumbnail(paths[0], max_dim=256)
            assert thumb is not None
            with Image.open(io.BytesIO(thumb)) as opened_t:
                self.assertLessEqual(max(opened_t.size), 256)

            cfg = AuraConfig(llm_provider="ollama", ollama_enabled=True, vision_vetting_enabled=True)
            llm = LLMClient(cfg, SecretStore(allow_keyring=False))
            batch = [
                {"id": 101, "local_path": str(paths[0]), "source": "wallhaven", "title": "Alps"},
                {"id": 102, "local_path": str(paths[1]), "source": "wikimedia", "title": "Sign"},
            ]
            sess = _RecordingSession(
                lambda u, h, p: _FakeHttpResp(
                    200,
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "items": [
                                        {"slot": 1, "fit": 0.92, "reject": False, "reason": "crisp alpine peak"},
                                        {"slot": 2, "fit": 0.1, "reject": True, "reason": "road sign"},
                                    ]
                                }
                            )
                        }
                    },
                )
            )
            vetted = asyncio.run(
                vet_candidates_batch(
                    llm,
                    sess,
                    batch,
                    theme_prompt="skiing the alps",
                    aesthetic_rubric=["clean peaks"],
                    avoid_subjects=["signs"],
                    solar_phase="day",
                    is_dark=False,
                )
            )
            self.assertEqual(vetted[101][1], False)
            self.assertGreater(vetted[101][0], 0.9)
            self.assertEqual(vetted[102][1], True)

    def test_query_hygiene_and_curator_turn(self) -> None:
        self.assertEqual(sanitize_search_query("skiing Alps nice scene"), "skiing Alps")
        self.assertEqual(sanitize_search_query("chalet mountain emotions"), "chalet mountain")
        self.assertEqual(sanitize_search_query("powder backcountry skiing"), "powder backcountry skiing")
        self.assertEqual(sanitize_search_query("nice clean modern shot"), "")

        prof = apply_steer_deterministic({}, "clean modern aesthetic powder skiing, no crowd")
        self.assertIn("powder", prof["subject_boosts"])
        self.assertIn("crowd", prof["avoid_subjects"])
        self.assertTrue(any("clean" in r or "modern" in r for r in prof["aesthetic_rubric"]))

        # Deterministic curator reset fallback sanitizes meta words completely
        cfg_off = AuraConfig(ollama_enabled=False, llm_provider="ollama")
        llm_off = LLMClient(cfg_off, SecretStore(allow_keyring=False))
        sess_off = _RecordingSession(lambda u, h, p: _FakeHttpResp(500, ""))
        res = asyncio.run(
            run_curator_turn(
                llm_off,
                sess_off,
                user_message="Reset narrow filters and show me 4 crisp modern alpine skiing or snowy chalet wallpapers",
                theme={"id": 8, "name": "skiing-the-alps", "prompt": "skiing the alps"},
                taste={"avoid_subjects": ["clean mountain shots"], "steering_notes": ["technical ski shot"]},
                queries={"day": ["skiing Alps nice scene"]},
                current_wp=None,
                current_image_jpeg=None,
                solar_phase="day",
                is_dark=False,
                chat_history=[],
            )
        )
        self.assertEqual(res["action"], "broaden_search")
        self.assertTrue(res["reset_filters"])
        joined_q = " ".join(res["search_queries"]["day"]).lower()
        self.assertNotIn("nice", joined_q)
        self.assertNotIn("scene", joined_q)
        self.assertNotIn("reset", joined_q)
        self.assertNotIn("modern", joined_q)
        self.assertTrue("skiing" in joined_q or "chalet" in joined_q)

    def test_gemini_fallback_chain_thinking_and_ollama_override(self) -> None:
        cfg = AuraConfig(llm_provider="gemini", ollama_enabled=True, ollama_model="qwen3.5:9b")
        secrets = SecretStore(allow_keyring=False)
        llm = LLMClient(cfg, secrets)

        def _cascade_handler(url: str, hdrs: dict, payload: dict):
            if "gemini-3-flash-preview" in url:
                return _FakeHttpResp(503, "busy")
            if "gemini-2.5-flash" in url:  # retired: must not be tried
                return _FakeHttpResp(404, "no longer available")
            if "gemini-3.5-flash-lite" in url:
                return _FakeHttpResp(
                    200,
                    {"candidates": [{"content": {"parts": [{"text": '{"winner": "flash-lite"}'}]}}]},
                )
            return _FakeHttpResp(500, "unexpected")

        with patch.object(llm, "_get_key", side_effect=lambda p: "gem-k" if p == "gemini" else None):
            sess = _RecordingSession(_cascade_handler)
            out, provider = asyncio.run(
                llm.chat_json(
                    sess,  # type: ignore[arg-type]
                    system_prompt="sys",
                    messages=[{"role": "user", "content": "hi"}],
                    thinking="medium",
                )
            )
            self.assertEqual(provider, "gemini")
            self.assertEqual(out, {"winner": "flash-lite"})
            self.assertEqual(len(sess.calls), 2)
            self.assertFalse(any("gemini-2.5-flash" in call[0] for call in sess.calls))
            for call in sess.calls:
                self.assertEqual(
                    call[2]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "medium"
                )

        # Full Gemini exhaustion cascades cleanly to ollama_model_override then configured ollama_model
        cfg_ol = AuraConfig(llm_provider="gemini", ollama_enabled=True, ollama_model="qwen3.5:9b")
        llm_ol = LLMClient(cfg_ol, secrets)

        def _ollama_fallback_handler(url: str, hdrs: dict, payload: dict):
            if "generativelanguage.googleapis.com" in url:
                return _FakeHttpResp(503, "down")
            if payload.get("model") == "gemma4:26b":
                return _FakeHttpResp(500, "override failed")
            return _FakeHttpResp(200, {"message": {"content": '{"ok": "qwen-fallback"}'}})

        with patch.object(llm_ol, "_get_key", side_effect=lambda p: "gem-k" if p == "gemini" else None):
            sess2 = _RecordingSession(_ollama_fallback_handler)
            out2, provider2 = asyncio.run(
                llm_ol.chat_json(
                    sess2,  # type: ignore[arg-type]
                    system_prompt="sys",
                    messages=[{"role": "user", "content": "hi"}],
                    thinking="medium",
                    keep_alive="0s",
                    ollama_model_override="gemma4:26b",
                )
            )
            self.assertEqual(provider2, "ollama")
            self.assertEqual(out2, {"ok": "qwen-fallback"})
            gemini_urls = [c[0] for c in sess2.calls if "googleapis" in c[0]]
            self.assertEqual(len(gemini_urls), 2)
            self.assertIn("gemini-3.5-flash-lite", gemini_urls[1])
            ollama_payloads = [c[2] for c in sess2.calls if "/api/chat" in c[0]]
            self.assertEqual([p["model"] for p in ollama_payloads], ["gemma4:26b", "qwen3.5:9b"])
            self.assertTrue(all(p["think"] is True and p["keep_alive"] == "0s" for p in ollama_payloads))

    def test_vision_vets_ai_gen_individually_at_1024px(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ai_img = Path(tmp) / "ai.jpg"
            photo_img = Path(tmp) / "photo.jpg"
            Image.new("RGB", (2560, 1600), (20, 40, 80)).save(ai_img, quality=92)
            Image.new("RGB", (2000, 1250), (30, 60, 90)).save(photo_img, quality=92)

            class _FakeVisionLLM:
                def __init__(self) -> None:
                    self.calls: list[dict] = []

                def status(self) -> dict:
                    return {"vision_enabled": True}

                async def chat_json(self, session, **kwargs):
                    self.calls.append(kwargs)
                    prompt = kwargs.get("system_prompt", "")
                    if "2x2 contact sheet" in prompt:
                        return {"items": [{"slot": 1, "fit": 0.85, "reject": False, "reason": "clean photo"}]}, "gemini"
                    return {"fit": 0.15, "reject": True, "reason": "tram wheels disconnected"}, "gemini"

            vllm = _FakeVisionLLM()
            batch = [
                {"id": 101, "source": "ai_gen", "title": "Cliff tram", "local_path": str(ai_img)},
                {"id": 102, "source": "unsplash", "title": "Neon rain", "local_path": str(photo_img)},
            ]
            verdicts = asyncio.run(
                vet_candidates_batch(
                    vllm,  # type: ignore[arg-type]
                    None,  # type: ignore[arg-type]
                    batch,
                    theme_prompt="cyberpunk landscapes",
                    aesthetic_rubric=["no floating fixtures"],
                    avoid_subjects=[],
                    solar_phase="night",
                    is_dark=True,
                )
            )
            self.assertEqual(verdicts[101], (0.15, True, "tram wheels disconnected"))
            self.assertEqual(verdicts[102], (0.85, False, "clean photo"))
            self.assertEqual(len(vllm.calls), 2)
            ai_img_bytes = vllm.calls[0]["image_jpeg_bytes"]
            with Image.open(io.BytesIO(ai_img_bytes)) as opened:
                self.assertEqual(max(opened.size), 1024)
            # AI-only batch must never build a 2x2 contact sheet
            vllm_ai_only = _FakeVisionLLM()
            with patch("aura.vision.build_contact_sheet") as mock_sheet:
                asyncio.run(
                    vet_candidates_batch(
                        vllm_ai_only,  # type: ignore[arg-type]
                        None,  # type: ignore[arg-type]
                        [batch[0]],
                        theme_prompt="cyberpunk landscapes",
                        aesthetic_rubric=[],
                        avoid_subjects=[],
                        solar_phase="night",
                        is_dark=True,
                    )
                )
                mock_sheet.assert_not_called()


if __name__ == "__main__":
    unittest.main()
