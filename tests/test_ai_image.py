"""Unit tests for optional AI wallpaper generation, config, prompt building, and mixing."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import random
import stat
import tempfile
import textwrap
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from PIL import Image

from aura.ai_image import (
    _generate_via_local,
    _gpu_busy,
    _nvidia_all_suspended,
    build_wallpaper_prompt,
    choose_aspect_ratio,
    generate_ai_wallpaper,
    generate_ai_wallpaper_detailed,
)
from tests.test_image_generators import _install, _power_tree
from aura.config import AuraConfig, load_config, save_config
from aura.db import AuraDB
from aura.llm import LLMClient
from aura.recommender import select_next_wallpaper
from aura.secrets import SecretStore
from aura.solar import SolarState


def _make_png_b64(width: int = 1536, height: int = 1024, color: tuple[int, int, int] = (30, 50, 80)) -> str:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class _FakeHttpResp:
    def __init__(self, status: int, body: dict[str, Any] | str):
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
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def post(self, url: str, *, json=None, headers=None, **kwargs):
        hdrs = dict(headers or {})
        body = dict(json or {})
        self.calls.append((url, hdrs, body))
        return self.handler(url, hdrs, body)


class TestAIWallpaperGeneration(unittest.TestCase):
    def test_config_roundtrip_and_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg = AuraConfig(
                ai_wallpapers_enabled=True,
                ai_wallpaper_model="gemini-3.1-flash-image",
                ai_wallpaper_ratio=1.8,
            )
            save_config(cfg, cfg_path)
            loaded = load_config(cfg_path)
            self.assertTrue(loaded.ai_wallpapers_enabled)
            self.assertEqual(loaded.ai_wallpaper_model, "gemini-3.1-flash-image")
            self.assertEqual(loaded.ai_wallpaper_ratio, 1.0)

            loaded.apply_patch({"ai_wallpapers_enabled": False, "ai_wallpaper_ratio": -0.4})
            self.assertFalse(loaded.ai_wallpapers_enabled)
            self.assertEqual(loaded.ai_wallpaper_ratio, 0.0)

        llm = LLMClient(AuraConfig(ai_wallpapers_enabled=True), SecretStore(allow_keyring=False))
        st = llm.status()
        self.assertTrue(st["ai_wallpapers_enabled"])
        self.assertEqual(st["ai_wallpaper_model"], "gemini-3.1-flash-image")

    def test_choose_aspect_ratio(self) -> None:
        self.assertEqual(choose_aspect_ratio(2560, 1600), "3:2")
        self.assertEqual(choose_aspect_ratio(3840, 2160), "16:9")
        self.assertEqual(choose_aspect_ratio(3440, 1440), "21:9")
        self.assertEqual(choose_aspect_ratio(1600, 1200), "4:3")

    def test_build_wallpaper_prompt_solar_phases_and_taste(self) -> None:
        taste = {
            "subject_boosts": ["fresh powder", "dolomites"],
            "aesthetic_rubric": ["crisp natural contrast"],
            "avoid_subjects": ["skier portraits", "crowds"],
            "steering_notes": ["dramatic ridgelines"],
        }
        prompts: dict[str, str] = {}
        for phase, dark in (("dawn", False), ("day", False), ("dusk", True), ("night", True)):
            prompt_text, title = build_wallpaper_prompt(
                "skiing the alps",
                solar_phase=phase,
                is_dark=dark,
                taste_profile=taste,
                rng=random.Random(7),
            )
            prompts[phase] = prompt_text
            self.assertTrue(title.startswith("AI: skiing the alps"))
            self.assertIn(f"({phase.capitalize()})", title)
            self.assertLessEqual(len(title), 60)
            self.assertIn("fresh powder", prompt_text)
            self.assertIn("crisp natural contrast", prompt_text)
            self.assertIn("Avoid: skier portraits, crowds", prompt_text)
            self.assertIn("NO text", prompt_text)

        self.assertNotEqual(prompts["day"], prompts["night"])
        self.assertIn("daylight", prompts["day"])
        self.assertIn("moonlight", prompts["night"])
        self.assertIn("sunset", prompts["dusk"])
        self.assertIn("sunrise", prompts["dawn"])

    def test_generate_ai_wallpaper_gemini_success_400_retry_and_404_fallback(self) -> None:
        img_b64 = _make_png_b64(1536, 1024)
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)

            def _ok_handler(url: str, headers: dict, body: dict):
                return _FakeHttpResp(
                    200,
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "image/png",
                                                "data": img_b64,
                                            }
                                        }
                                    ]
                                }
                            }
                        ]
                    },
                )

            sess = _RecordingSession(_ok_handler)
            res = asyncio.run(
                generate_ai_wallpaper(
                    sess,
                    gemini_api_key="gem-secret-test",
                    model="gemini-3.1-flash-image",
                    prompt="alpine night scene",
                    cache_dir=cache_dir,
                    display_w=2560,
                    display_h=1600,
                )
            )
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res.provider, "gemini")
            self.assertEqual(res.model, "gemini-3.1-flash-image")
            self.assertEqual((res.width, res.height), (1536, 1024))
            self.assertTrue(res.path.exists())
            url, hdrs, body = sess.calls[0]
            self.assertIn("gemini-3.1-flash-image:generateContent", url)
            self.assertEqual(hdrs.get("x-goog-api-key"), "gem-secret-test")
            self.assertEqual(body["generationConfig"]["responseModalities"], ["IMAGE"])
            self.assertEqual(
                body["generationConfig"]["imageConfig"],
                {"aspectRatio": "3:2", "imageSize": "2K"},
            )

            # 400 on first imageSize payload -> retries cleanly without imageSize
            attempt_counter = {"n": 0}

            def _retry_400_handler(url: str, headers: dict, body: dict):
                attempt_counter["n"] += 1
                if attempt_counter["n"] == 1:
                    return _FakeHttpResp(400, '{"error":{"message":"imageSize unsupported"}}')
                return _ok_handler(url, headers, body)

            sess400 = _RecordingSession(_retry_400_handler)
            res400 = asyncio.run(
                generate_ai_wallpaper(
                    sess400,
                    gemini_api_key="gem-secret-test",
                    model="gemini-3.1-flash-image",
                    prompt="alpine night scene",
                    cache_dir=cache_dir,
                    display_w=2560,
                    display_h=1600,
                )
            )
            self.assertIsNotNone(res400)
            self.assertEqual(len(sess400.calls), 2)
            self.assertNotIn("imageSize", sess400.calls[1][2]["generationConfig"].get("imageConfig", {}))

            # 404 on primary model -> automatic fallback to gemini-2.5-flash-image
            def _fallback_404_handler(url: str, headers: dict, body: dict):
                if "gemini-2.5-flash-image" not in url:
                    return _FakeHttpResp(404, "model not found")
                return _ok_handler(url, headers, body)

            sess404 = _RecordingSession(_fallback_404_handler)
            res404 = asyncio.run(
                generate_ai_wallpaper(
                    sess404,
                    gemini_api_key="gem-secret-test",
                    model="gemini-3.1-flash-image",
                    prompt="alpine night scene",
                    cache_dir=cache_dir,
                    display_w=3840,
                    display_h=2160,
                )
            )
            self.assertIsNotNone(res404)
            assert res404 is not None
            self.assertEqual(res404.model, "gemini-2.5-flash-image")
            self.assertEqual(len(sess404.calls), 3)

    def test_generate_ai_wallpaper_openai_fallback(self) -> None:
        img_b64 = _make_png_b64(1536, 1024)
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)

            def _openai_handler(url: str, headers: dict, body: dict):
                return _FakeHttpResp(200, {"data": [{"b64_json": img_b64}]})

            sess = _RecordingSession(_openai_handler)
            res = asyncio.run(
                generate_ai_wallpaper(
                    sess,
                    gemini_api_key=None,
                    openai_api_key="openai-test-key",
                    openai_base_url="https://api.openai.com/v1",
                    prompt="sunrise ridge",
                    cache_dir=cache_dir,
                )
            )
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res.provider, "openai")
            self.assertEqual(res.model, "gpt-image-1")
            self.assertTrue(res.path.exists())
            url, hdrs, body = sess.calls[0]
            self.assertEqual(url, "https://api.openai.com/v1/images/generations")
            self.assertEqual(hdrs.get("Authorization"), "Bearer openai-test-key")
            self.assertEqual(body["size"], "1536x1024")

    def test_generate_ai_wallpaper_detailed_reports_429_quota_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)

            def _quota_handler(url: str, headers: dict, body: dict):
                return _FakeHttpResp(
                    429,
                    '{"error": {"code": 429, "message": "You exceeded your current quota"}}',
                )

            sess = _RecordingSession(_quota_handler)
            res = asyncio.run(
                generate_ai_wallpaper_detailed(
                    sess,
                    gemini_api_key="gem-secret-test",
                    model="gemini-3.1-flash-image",
                    prompt="alpine night scene",
                    cache_dir=cache_dir,
                )
            )
            self.assertIsNone(res.image)
            self.assertTrue(res.quota_exceeded)
            self.assertIn("HTTP 429", res.error)
            self.assertIn("billing", res.error.lower())

    def test_recommender_gates_and_interleaves_ai_wallpapers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AuraDB(Path(tmp) / "state.db")
            try:
                theme = db.get_active_theme()
                day_state = SolarState(
                    phase="day",
                    is_dark=False,
                    target_luma_range=(0.32, 0.88),
                    next_transition_at=None,
                    next_transition_label="Sunset 18:00",
                    source="test",
                )
                ai_wp = db.upsert_wallpaper(
                    source="ai_gen",
                    external_id="ai1",
                    url_full="",
                    title="AI Alpine Dawn",
                    mean_luma=0.55,
                    palette={"p90_luma": 0.72},
                )
                real_wp = db.upsert_wallpaper(
                    source="unsplash",
                    external_id="real1",
                    url_full="https://x/real1.jpg",
                    title="Real Alpine Ridge",
                    mean_luma=0.55,
                    palette={"p90_luma": 0.72},
                )
                db.link_wallpaper_theme(ai_wp["id"], theme["id"], "day", 2.0)
                db.link_wallpaper_theme(real_wp["id"], theme["id"], "day", 1.9)

                # When ai_wallpapers_enabled=False, queued ai_gen must be skipped
                cfg_off = AuraConfig(ai_wallpapers_enabled=False)
                dec_off = select_next_wallpaper(
                    db, theme, day_state, cfg_off, now=1_000_000.0, rng=random.Random(1)
                )
                self.assertIsNotNone(dec_off.wallpaper)
                self.assertEqual(dec_off.wallpaper["id"], real_wp["id"])

                # Two photos were shown already, so an AI wallpaper fits under the 35% ratio
                for n in range(2):
                    shown = db.upsert_wallpaper(
                        source="unsplash", external_id=f"old{n}", url_full=f"https://x/old{n}.jpg", mean_luma=0.5
                    )
                    db.record_show(shown["id"], theme["id"], "day", now=999_000.0 + n)

                # When ai_wallpapers_enabled=True and no recent ai_gen -> prefers ai_gen
                cfg_on = AuraConfig(ai_wallpapers_enabled=True, ai_wallpaper_ratio=0.35)
                dec_on = select_next_wallpaper(
                    db, theme, day_state, cfg_on, now=1_000_000.0, rng=random.Random(1)
                )
                self.assertIsNotNone(dec_on.wallpaper)
                self.assertEqual(dec_on.wallpaper["id"], ai_wp["id"])

                # After ai_gen was just shown, another queued ai_gen yields to real photo
                db.record_show(ai_wp["id"], theme["id"], "day", now=1_000_000.0)
                ai_wp2 = db.upsert_wallpaper(
                    source="ai_gen",
                    external_id="ai2",
                    url_full="",
                    title="AI Alpine Peak",
                    mean_luma=0.55,
                    palette={"p90_luma": 0.72},
                )
                db.link_wallpaper_theme(ai_wp2["id"], theme["id"], "day", 2.0)
                dec_alt = select_next_wallpaper(
                    db, theme, day_state, cfg_on, now=1_000_100.0, rng=random.Random(1)
                )
                self.assertIsNotNone(dec_alt.wallpaper)
                self.assertEqual(dec_alt.wallpaper["id"], real_wp["id"])

                # Favorited ai_gen remains valid inside Favorites even if ai_wallpapers_enabled=False
                db.record_upvote(ai_wp["id"], theme["id"], "day", now=1_000_200.0)
                fav_theme = db.activate_theme_by_slug_or_id("favorites")
                assert fav_theme is not None
                dec_fav = select_next_wallpaper(
                    db, fav_theme, day_state, cfg_off, now=1_000_500.0, rng=random.Random(1)
                )
                self.assertIsNotNone(dec_fav.wallpaper)
                self.assertEqual(dec_fav.wallpaper["id"], ai_wp["id"])
            finally:
                db.close()


class TestNvidiaRtd3AndLocalCancel(unittest.TestCase):
    def _pci_dev(
        self, root: Path, addr: str, vendor: str, pci_class: str, runtime_status: str
    ) -> None:
        dev = root / addr
        (dev / "power").mkdir(parents=True)
        (dev / "vendor").write_text(vendor + "\n")
        (dev / "class").write_text(pci_class + "\n")
        (dev / "power" / "runtime_status").write_text(runtime_status + "\n")

    def test_nvidia_all_suspended_and_gpu_busy_skips_nvidia_smi(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pci = Path(tmp) / "pci"
            # Suspended NVIDIA 3D controller + active Intel iGPU + active NVIDIA HDA audio
            self._pci_dev(pci, "0000:01:00.0", "0x10de", "0x030200", "suspended")
            self._pci_dev(pci, "0000:01:00.1", "0x10de", "0x040300", "active")
            self._pci_dev(pci, "0000:00:02.0", "0x8086", "0x030000", "active")
            self.assertTrue(_nvidia_all_suspended(pci))

            with (
                patch("aura.ai_image._nvidia_all_suspended", return_value=True),
                patch("aura.ai_image.shutil.which", side_effect=AssertionError("must not call nvidia-smi")),
                patch(
                    "aura.ai_image.asyncio.create_subprocess_exec",
                    side_effect=AssertionError("must not spawn nvidia-smi"),
                ),
            ):
                self.assertFalse(asyncio.run(_gpu_busy(40)))

    def test_nvidia_all_suspended_false_when_active_or_no_nvidia_gpu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            active_pci = Path(tmp) / "active"
            self._pci_dev(active_pci, "0000:01:00.0", "0x10de", "0x030000", "active")
            self.assertFalse(_nvidia_all_suspended(active_pci))

            non_nv_pci = Path(tmp) / "intel_only"
            self._pci_dev(non_nv_pci, "0000:00:02.0", "0x8086", "0x030000", "suspended")
            self.assertFalse(_nvidia_all_suspended(non_nv_pci))

            self.assertFalse(_nvidia_all_suspended(Path(tmp) / "missing"))

    def test_generate_via_local_cancel_event_sends_sigterm_and_cleans_temp_png(self) -> None:
        async def go() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                models = root / "models"
                _install(models, "z-image-turbo")
                cache = root / "cache"
                cache.mkdir()
                marker = root / "sigterm_received.txt"
                started = root / "started.txt"
                sd_cli = root / "bin" / "sd-cli"
                sd_cli.parent.mkdir(parents=True)
                sd_cli.write_text(
                    textwrap.dedent(
                        f"""\
                        #!/usr/bin/env python3
                        import pathlib, signal, sys, time
                        args = sys.argv[1:]
                        out_path = pathlib.Path(args[args.index("-o") + 1])
                        out_path.write_bytes(b"partial-png")
                        def on_term(signum, _frame):
                            pathlib.Path({str(marker)!r}).write_text(str(signum))
                            sys.exit(0)
                        signal.signal(signal.SIGTERM, on_term)
                        pathlib.Path({str(started)!r}).write_text("ready")
                        time.sleep(30)
                        """
                    )
                )
                sd_cli.chmod(sd_cli.stat().st_mode | stat.S_IXUSR)

                cancel_event = asyncio.Event()

                async def trigger_cancel() -> None:
                    deadline = asyncio.get_running_loop().time() + 5.0
                    while not started.exists() and asyncio.get_running_loop().time() < deadline:
                        await asyncio.sleep(0.02)
                    cancel_event.set()

                with patch("aura.ai_image.local_idle_reason", new=AsyncMock(return_value=None)):
                    canceller = asyncio.create_task(trigger_cancel())
                    res = await _generate_via_local(
                        sd_binary=sd_cli,
                        model_dir=models,
                        prompt="alpine sunrise",
                        cache_dir=cache,
                        display_w=2560,
                        display_h=1600,
                        power_dir=_power_tree(root / "ps", "1"),
                        model_key="z-image-turbo",
                        cancel_event=cancel_event,
                    )
                    await canceller

                self.assertIsNone(res.image)
                self.assertTrue(res.cancelled)
                self.assertIn("cancelled", res.error)
                self.assertTrue(marker.exists(), "sd-cli process group did not receive SIGTERM")
                self.assertEqual(list(cache.glob("ai_local_*.png")), [])

                # Pre-set cancel_event exits immediately without launching subprocess
                pre_set = asyncio.Event()
                pre_set.set()
                with patch(
                    "aura.ai_image.asyncio.create_subprocess_exec",
                    side_effect=AssertionError("must not spawn when already cancelled"),
                ):
                    pre_res = await _generate_via_local(
                        sd_binary=sd_cli,
                        model_dir=models,
                        prompt="alpine sunrise",
                        cache_dir=cache,
                        display_w=2560,
                        display_h=1600,
                        power_dir=_power_tree(root / "ps2", "1"),
                        model_key="z-image-turbo",
                        cancel_event=pre_set,
                    )
                self.assertTrue(pre_res.cancelled)
                self.assertIsNone(pre_res.image)

        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
