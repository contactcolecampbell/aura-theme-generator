"""Tests for holistic overnight reflection, global taste hygiene, DPMS off, and solar deferral."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image

from aura.ai_image import GeneratedImage, GenerationResult
from aura.art_director import HOUSE_RULES, Scene, build_request
from aura.daemon import AuraDaemon
from aura.db import AuraDB
from aura.llm import LLMClient
from aura.paths import get_paths
from aura.plasma import apply_color_scheme_transition, is_display_off, is_fullscreen_or_inhibited
from aura.reflection import ReflectionResult, run_reflection, sanitize_global_taste
from aura.secrets import SecretStore
from aura.solar import SolarState


def _env(tmp: str) -> dict[str, str]:
    return {
        "AURA_CONFIG_DIR": str(Path(tmp) / "cfg"),
        "AURA_DATA_DIR": str(Path(tmp) / "data"),
        "AURA_CACHE_DIR": str(Path(tmp) / "cache"),
        "AURA_COLOR_SCHEMES_DIR": str(Path(tmp) / "schemes"),
        # Keep the host's live nightshiftd state out of the overnight scheduling tests.
        "XDG_RUNTIME_DIR": str(Path(tmp) / "runtime"),
    }


class _CapturingLLM:
    def __init__(self, reply: dict[str, Any] | None, provider: str = "gemini") -> None:
        self.reply = reply
        self.provider = provider
        self.calls: list[dict[str, Any]] = []

    async def chat_json(self, session: Any, **kwargs: Any) -> tuple[dict[str, Any] | None, str]:
        self.calls.append(kwargs)
        return self.reply, (self.provider if self.reply is not None else "none")


class TestReflection(unittest.TestCase):
    def test_sanitize_global_taste_strips_lighting_and_theme_poison(self) -> None:
        dirty = {
            "avoid_tags": [
                "night",
                "Night",
                "landscapes",
                "city",
                "neon text overlays",
                "watermarks",
            ],
            "avoid_subjects": ["daylight", "dawn", "mountain", "blurry CGI artifacts"],
            "boost_tags": ["ai_generated", "review", "neon", "tokyo"],
            "likes": ["moody rain", "moody rain", "rain reflections"],
        }
        cleaned = sanitize_global_taste(
            dirty,
            theme_prompts=["Cyberpunk Landscapes", "Alpine Peaks"],
            extra_remove=["watermarks"],
        )
        self.assertEqual(cleaned["avoid_tags"], ["neon text overlays"])
        self.assertEqual(cleaned["avoid_subjects"], ["blurry CGI artifacts"])
        self.assertEqual(cleaned["boost_tags"], ["neon", "tokyo"])
        self.assertEqual(cleaned["likes"], ["moody rain", "rain reflections"])

    def test_sanitize_global_taste_extra_remove_reaches_every_list(self) -> None:
        dirty = {
            "likes": ["Narrow alleys", "photorealistic textures"],
            "dislikes": ["wide panoramas", "transformer robots"],
            "boost_tags": ["tokyo", "film grain"],
            "subject_boosts": ["small cyberpunk streets", "stone structures"],
            "aesthetic_rubric": ["focus on narrow, intimate compositions", "strict photorealism"],
            "avoid_tags": ["robot"],
        }
        cleaned = sanitize_global_taste(
            dirty,
            extra_remove=[
                "narrow alleys",
                "wide panoramas",
                "tokyo",
                "small cyberpunk streets",
                "focus on narrow, intimate compositions",
            ],
        )
        self.assertEqual(cleaned["likes"], ["photorealistic textures"])
        self.assertEqual(cleaned["dislikes"], ["transformer robots"])
        self.assertEqual(cleaned["boost_tags"], ["film grain"])
        self.assertEqual(cleaned["subject_boosts"], ["stone structures"])
        self.assertEqual(cleaned["aesthetic_rubric"], ["strict photorealism"])
        self.assertEqual(cleaned["avoid_tags"], ["robot"])

    def test_run_reflection_heals_drift_and_preserves_steering_and_user_description(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            paths = get_paths()
            db = AuraDB(paths.db_path)
            try:
                theme, _ = db.create_or_activate_theme(
                    "cyberpunk landscapes with connected monorails and varied architecture integrated into natural scenery"
                )
                db.set_theme_description(
                    theme["id"],
                    "User-written description stays untouched.",
                    source="user",
                )
                db.update_theme_taste(
                    theme["id"],
                    {
                        "likes": ["rain reflections"],
                        "dislikes": ["toy cars"],
                        "boost_tags": ["obviously", "another", "neon"],
                        "avoid_tags": ["cyberpunk", "night", "out", "ai_generated", "transformer"],
                        "avoid_subjects": ["trams", "bridges"],
                        "steering_notes": ["military spin on 25% of them"],
                    },
                )
                db.update_theme_queries(
                    theme["id"],
                    {
                        "day": ["cyberpunk landscape"],
                        "twilight": ["cyberpunk twilight"],
                        "night": ["cyberpunk night"],
                        "negative": ["out", "cyberpunk", "mechs"],
                    },
                )
                db.set_global_taste(
                    {"avoid_tags": ["night", "landscapes", "neon text overlays"]}
                )
                wp = db.upsert_wallpaper(
                    source="ai_gen",
                    external_id="broken-tram-43",
                    url_full="local://43",
                    url_thumb="local://43",
                    title="Broken cliff cable tram",
                    width=2560,
                    height=1600,
                    mean_luma=0.08,
                    palette={"p90_luma": 0.14},
                    local_path=str(Path(tmp) / "fake.jpg"),
                    gen_prompt="A dark cyberpunk cliff with an impossible cable-tram car.",
                    gen_model="z-image-turbo",
                )
                wp_id = wp["id"]
                db.record_downvote(
                    wp_id,
                    theme["id"],
                    "night",
                    reason="the tram isn't attached to rails",
                )
                db.add_chat_message(
                    theme["id"],
                    "user",
                    "Less brutalism, more varied futuristic architecture.",
                )

                fresh_theme = db.get_theme(theme["id"])
                assert fresh_theme is not None
                fake_llm = _CapturingLLM(
                    {
                        "summary": "Restored clean brief and moved rail/vehicle rules into prompt_rules.",
                        "theme_prompt": "cyberpunk landscapes with varied futuristic architecture",
                        "description": "This should NOT overwrite a user description.",
                        "queries": {
                            "day": ["cyberpunk landscape varied futuristic architecture dusk"],
                            "twilight": ["cyberpunk mountain city twilight rain"],
                            "night": ["cyberpunk city night neon rain"],
                            "negative": ["out", "cyberpunk", "mechs", "text"],
                        },
                        "taste_updates": {
                            "likes": ["rain reflections", "varied futuristic architecture"],
                            "dislikes": ["CGI plastic look"],
                            "avoid_subjects": [],
                            "aesthetic_rubric": [
                                "Reject vehicles without continuous rails or impossible ship hulls"
                            ],
                            "prompt_rules": [
                                "Keep rail and cable-tram vehicles grounded on continuous rails with overhead cables",
                                "Match vehicle engineering to terrain; avoid ship hulls on cliffs",
                            ],
                            "steering_notes": ["llm must not overwrite user steering_notes"],
                        },
                        "global_avoid_remove": ["landscapes"],
                    }
                )
                res = asyncio.run(
                    run_reflection(
                        db,
                        fake_llm,  # type: ignore[arg-type]
                        MagicMock(),
                        fresh_theme,
                        ollama_model="gemma4:26b",
                    )
                )
                self.assertIsInstance(res, ReflectionResult)
                assert res is not None
                self.assertTrue(res.updated_prompt)
                self.assertFalse(res.updated_description)
                self.assertTrue(res.updated_taste)
                self.assertTrue(res.updated_queries)
                self.assertTrue(res.sanitized_global_taste)

                self.assertEqual(len(fake_llm.calls), 1)
                call = fake_llm.calls[0]
                self.assertEqual(call["thinking"], "medium")
                self.assertEqual(call["keep_alive"], "0s")
                self.assertEqual(call["ollama_model_override"], "gemma4:26b")
                sent = json.loads(call["messages"][0]["content"])
                self.assertEqual(
                    sent["recent_feedback"][0]["gen_prompt"],
                    "A dark cyberpunk cliff with an impossible cable-tram car.",
                )

                healed = db.get_theme(theme["id"])
                assert healed is not None
                self.assertEqual(
                    healed["prompt"],
                    "cyberpunk landscapes with varied futuristic architecture",
                )
                self.assertEqual(
                    healed["description"],
                    "User-written description stays untouched.",
                )
                self.assertEqual(
                    healed["taste_profile"]["steering_notes"],
                    ["military spin on 25% of them"],
                )
                self.assertEqual(
                    healed["taste_profile"]["avoid_subjects"],
                    [],
                )
                self.assertEqual(
                    healed["taste_profile"]["avoid_tags"],
                    ["transformer"],
                )
                self.assertEqual(
                    healed["taste_profile"]["boost_tags"],
                    ["neon"],
                )
                self.assertEqual(
                    healed["queries"]["negative"],
                    ["mechs", "text"],
                )
                self.assertIn(
                    "Keep rail and cable-tram vehicles grounded on continuous rails with overhead cables",
                    healed["taste_profile"]["prompt_rules"],
                )
                self.assertEqual(
                    db.get_global_taste()["avoid_tags"],
                    ["neon text overlays"],
                )
            finally:
                db.close()

    def test_art_director_includes_rule_9_and_prompt_rules(self) -> None:
        self.assertIn("9. Mechanical and structural realism", HOUSE_RULES)
        _system_msg, user_msg = build_request(
            theme_name="Cyberpunk Landscapes",
            theme_prompt="cyberpunk landscapes",
            theme_kind="custom",
            solar_phase="night",
            is_dark=True,
            theme_taste={
                "prompt_rules": ["Keep cable trams visibly hung from cables"],
                "aesthetic_rubric": ["No disconnected bridge decks"],
            },
            global_taste={},
            examples=[],
            recent_scenes=[],
            favorite_titles=[],
            imaginative=False,
            flying="",
        )
        self.assertIn("Prompt rules: Keep cable trams visibly hung from cables", user_msg)
        self.assertIn("Style rules: No disconnected bridge decks", user_msg)

    def test_overnight_tick_reflects_once_and_reloads_theme_before_drawing(self) -> None:
        seen_prompts: list[str] = []

        class _Gen:
            async def __call__(self, session: Any, **kw: Any) -> GenerationResult:
                seen_prompts.append(str(kw.get("prompt") or ""))
                uid = uuid.uuid4().hex[:12]
                path = Path(kw["cache_dir"]) / f"ai_{uid}.jpg"
                path.parent.mkdir(parents=True, exist_ok=True)
                prompt_s = str(kw.get("prompt") or "")
                lo, hi = (140, 210) if "| day" in prompt_s else (95, 130) if "| dawn" in prompt_s else (45, 78) if "| dusk" in prompt_s else (14, 38)
                blocks = Image.new("RGB", (8, 5))
                blocks.putdata(
                    [
                        (
                            lo + ((i * 11) % max(1, hi - lo)),
                            lo + ((i * 17) % max(1, hi - lo)),
                            lo + ((i * 23) % max(1, hi - lo)),
                        )
                        for i in range(40)
                    ]
                )
                blocks.resize((1792, 1120), Image.Resampling.BICUBIC).save(path, quality=90)
                return GenerationResult(
                    image=GeneratedImage(path, "local", "z-image-turbo", uid, 1792, 1120)
                )

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon = AuraDaemon(get_paths())
            try:
                daemon.secrets._allow_keyring = False
                daemon.session = MagicMock()
                daemon.display_w, daemon.display_h = 2560, 1600
                cfg = daemon.config
                cfg.ai_wallpapers_enabled = True
                cfg.local_ai_enabled = True
                cfg.overnight_ai_mode = "fixed"
                cfg.overnight_ai_count = 1
                cfg.overnight_reflect_enabled = True
                now = time.time()
                hour = datetime.fromtimestamp(now).hour
                cfg.overnight_start_hour, cfg.overnight_end_hour = hour, (hour + 2) % 24

                theme, _ = daemon.db.create_or_activate_theme(
                    "cyberpunk landscapes with connected monorails"
                )
                daemon.db.add_chat_message(theme["id"], "user", "stop focusing on monorails")

                async def _fake_chat_json(*a: Any, **kw: Any) -> tuple[dict[str, Any], str]:
                    return {
                        "summary": "Cleaned monorail drift",
                        "theme_prompt": "cyberpunk landscapes",
                        "taste_updates": {
                            "prompt_rules": ["Ground transit vehicles cleanly on tracks"]
                        },
                    }, "gemini"

                async def _fake_direct(
                    t: dict[str, Any], *a: Any, **kw: Any
                ) -> Scene:
                    phase = str(kw.get("solar_phase") or "night")
                    text = f"{t['prompt']} | {phase} neon wet street"
                    return Scene(
                        prompt=text,
                        scene=text,
                        title="scene-title",
                        imaginative=False,
                        provider="gemini",
                    )

                with patch.object(daemon.llm, "chat_json", side_effect=_fake_chat_json) as mock_chat, \
                        patch.object(daemon.llm, "status", return_value={"vision_enabled": False}), \
                        patch.object(daemon, "_has_ai_image_key", return_value=True), \
                        patch.object(daemon, "_direct_ai_scene", side_effect=_fake_direct), \
                        patch("aura.daemon.generate_ai_wallpaper_detailed", new=_Gen()), \
                        patch("aura.daemon.is_session_locked", new=AsyncMock(return_value=True)), \
                        patch("aura.daemon.is_on_ac_power", return_value=True), \
                        patch("aura.daemon.local_idle_reason", new=AsyncMock(return_value=None)):
                    made1 = asyncio.run(daemon._overnight_tick(now))
                    self.assertEqual(made1, 1)
                    self.assertEqual(mock_chat.call_count, 1)
                    self.assertTrue(seen_prompts[0].startswith("cyberpunk landscapes | "))

                    # Increasing overnight budget on the same night without new activity skips reflection.
                    cfg.overnight_ai_count = 2
                    made2 = asyncio.run(daemon._overnight_tick(now + 10.0))
                    self.assertEqual(made2, 1)
                    self.assertEqual(mock_chat.call_count, 1)
            finally:
                daemon.db.close()

    def test_nightshift_managed_batch_runs_the_review_without_requiring_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon = AuraDaemon(get_paths())
            try:
                daemon.secrets._allow_keyring = False
                daemon.session = MagicMock()
                cfg = daemon.config
                cfg.overnight_ai_mode = "fixed"
                cfg.overnight_ai_count = 0  # nothing to draw: the review still runs
                cfg.overnight_reflect_enabled = True
                theme, _ = daemon.db.create_or_activate_theme("abandoned industrial buildings")
                daemon.db.add_chat_message(theme["id"], "user", "only western mills")

                async def _fake_chat_json(*a: Any, **kw: Any) -> tuple[dict[str, Any], str]:
                    return {"summary": "Reviewed", "theme_prompt": None}, "ollama"

                idle = AsyncMock(return_value=True)
                with patch.object(daemon.llm, "chat_json", side_effect=_fake_chat_json) as mock_chat, \
                        patch.object(daemon, "_overnight_idle", new=idle):
                    made = asyncio.run(daemon._run_overnight_managed_task())
                self.assertEqual(made, 0)
                self.assertEqual(mock_chat.call_count, 1)
                idle.assert_awaited_with(require_lock=False)
                self.assertGreater(
                    float(daemon.db.get_meta(f"reflect_last_ts_{int(theme['id'])}", "0") or 0), 0.0
                )
            finally:
                daemon.db.close()


class TestDpmsAndSolarPause(unittest.TestCase):
    def test_is_display_off_sysfs_cases(self) -> None:
        self.assertFalse(is_display_off(Path("/nonexistent/drm/path")))

        with tempfile.TemporaryDirectory() as tmp:
            drm = Path(tmp)
            self.assertFalse(is_display_off(drm))

            edp = drm / "card1-eDP-1"
            edp.mkdir()
            (edp / "status").write_text("connected\n", encoding="utf-8")
            # Missing dpms file should not falsely pause swaps
            self.assertFalse(is_display_off(drm))

            (edp / "dpms").write_text("On\n", encoding="utf-8")
            self.assertFalse(is_display_off(drm))

            dp = drm / "card1-DP-1"
            dp.mkdir()
            (dp / "status").write_text("disconnected\n", encoding="utf-8")
            (dp / "dpms").write_text("On\n", encoding="utf-8")
            (edp / "dpms").write_text("Off\n", encoding="utf-8")
            # Disconnected outputs are ignored; all connected outputs are Off
            self.assertTrue(is_display_off(drm))

            # Second connected monitor is still On -> display is NOT off
            (dp / "status").write_text("connected\n", encoding="utf-8")
            self.assertFalse(is_display_off(drm))

            (dp / "dpms").write_text("Standby\n", encoding="utf-8")
            (edp / "dpms").write_text("Suspend\n", encoding="utf-8")
            self.assertTrue(is_display_off(drm))

    def test_is_fullscreen_or_inhibited_and_transition_respect_dpms_off(self) -> None:
        with patch("aura.plasma.is_display_off", return_value=True), \
                patch("aura.plasma.is_session_locked", new=AsyncMock(return_value=False)):
            self.assertTrue(asyncio.run(is_fullscreen_or_inhibited()))

    def test_scheduler_defers_solar_transition_until_display_turns_on(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
                daemon = AuraDaemon(get_paths())
                daemon.secrets._allow_keyring = False
                now = time.time()
                daemon._last_solar_phase = "day"
                daemon._last_solar_is_dark = False
                daemon._next_rotation_at = now + 3600.0

                dusk_state = SolarState(
                    phase="dusk",
                    is_dark=True,
                    target_luma_range=(0.015, 0.17),
                    next_transition_at=None,
                    next_transition_label="Night",
                    source="test",
                )
                inhibited = True

                async def _fake_inhibited() -> bool:
                    return inhibited

                try:
                    with patch.object(daemon.solar, "current_state", return_value=dusk_state), \
                            patch("aura.daemon.is_fullscreen_or_inhibited", side_effect=_fake_inhibited), \
                            patch.object(daemon, "rotate_now", new=AsyncMock(return_value={"ok": True})) as mock_rotate, \
                            patch.object(daemon, "_reapply_current_palette", new=AsyncMock()) as mock_reapply:
                        sleep_deferred = await daemon._scheduler_step(now=now)
                        mock_rotate.assert_not_awaited()
                        mock_reapply.assert_not_awaited()
                        self.assertEqual(daemon._last_solar_phase, "day")
                        self.assertTrue(daemon._solar_deferred)
                        self.assertLessEqual(sleep_deferred, 30.0)

                        inhibited = False
                        sleep_resumed = await daemon._scheduler_step(now=now + 20.0)
                        mock_rotate.assert_awaited_once_with(skipped_early=False, gentle=True)
                        self.assertEqual(daemon._last_solar_phase, "dusk")
                        self.assertTrue(daemon._last_solar_is_dark)
                        self.assertFalse(daemon._solar_deferred)
                        self.assertGreater(sleep_resumed, 30.0)
                finally:
                    for t in list(daemon._bg_tasks):
                        t.cancel()
                    if daemon._bg_tasks:
                        await asyncio.gather(*daemon._bg_tasks, return_exceptions=True)
                    daemon.db.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
