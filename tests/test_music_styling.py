"""Unit tests for live music mood steering across palette, recommender, and curator."""

from __future__ import annotations

import asyncio
import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aura.config import AuraConfig
from aura.curator import run_curator_turn
from aura.db import AuraDB
from aura.imaging import ImageFeatures
from aura.llm import LLMClient
from aura.palette import (
    contrast_ratio,
    generate_palette,
    rgb255_to_oklch,
)
from aura.recommender import score_candidate, select_next_wallpaper
from aura.secrets import SecretStore
from aura.solar import SolarState

_NEW_CURATOR_KEYS = ("music_overrides", "save_theme_name", "save_theme_mode", "ignore_current_source")
_LEGACY_CURATOR_KEYS = (
    "reply",
    "action",
    "reset_filters",
    "search_queries",
    "aesthetic_rubric",
    "subject_boosts",
    "avoid_subjects",
    "ban_current",
    "favorite_current",
    "provider",
)


def _hue_dist(a: float, b: float) -> float:
    return abs(((a - b + 540.0) % 360.0) - 180.0)


def _features(
    *,
    luma: float = 0.6,
    sat: float = 0.4,
    busy: float = 0.3,
    dom_hue: float = 130.0,
    acc_hue: float = 140.0,
    acc_chroma: float = 0.11,
) -> ImageFeatures:
    return ImageFeatures(
        width=2560,
        height=1600,
        phash=0,
        mean_luma=luma,
        p90_luma=min(1.0, luma + 0.15),
        saturation=sat,
        busyness=busy,
        dominant_hue_deg=dom_hue,
        accent_hue_deg=acc_hue,
        accent_chroma=acc_chroma,
        swatches_hex=["#102030", "#204060", "#406080", "#6080a0", "#80a0c0"],
    )


def _score(feats: ImageFeatures, *, mood: dict | None = None, tags=None, title: str = "") -> float:
    return score_candidate(
        feats,
        tags=list(tags or []),
        title=title,
        source="wallhaven",
        target_luma_range=(0.38, 0.88),
        display_w=2560,
        display_h=1600,
        prompt_terms=[],
        boost_tags=[],
        avoid_tags=[],
        mood_target=mood,
    )


class TestMusicPalette(unittest.TestCase):
    WARM = {"warmth": 0.9, "warmth_bias": 0.2, "energy": 0.8}
    COOL = {"warmth": 0.1, "warmth_bias": -0.2, "energy": 0.2}

    def test_none_and_empty_mood_bias_are_identical_to_legacy(self) -> None:
        feats = _features()
        for is_dark in (True, False):
            for strength in ("off", "subtle", "balanced"):
                base = generate_palette(feats, is_dark=is_dark, tint_strength=strength)
                self.assertEqual(base, generate_palette(feats, is_dark=is_dark, tint_strength=strength, mood_bias=None))
                self.assertEqual(base, generate_palette(feats, is_dark=is_dark, tint_strength=strength, mood_bias={}))

    def test_warm_and_cool_nudge_hues_within_bounds(self) -> None:
        feats = _features(dom_hue=130.0, acc_hue=140.0)
        base = generate_palette(feats, is_dark=True, tint_strength="balanced")
        warm = generate_palette(feats, is_dark=True, tint_strength="balanced", mood_bias=self.WARM)
        cool = generate_palette(feats, is_dark=True, tint_strength="balanced", mood_bias=self.COOL)

        # Warm moves toward ~48 deg, cool toward ~225 deg
        self.assertLess(_hue_dist(warm.dominant_hue_deg, 48.0), _hue_dist(base.dominant_hue_deg, 48.0))
        self.assertLess(_hue_dist(warm.accent_hue_deg, 48.0), _hue_dist(base.accent_hue_deg, 48.0))
        self.assertLess(_hue_dist(cool.dominant_hue_deg, 225.0), _hue_dist(base.dominant_hue_deg, 225.0))
        self.assertLess(_hue_dist(cool.accent_hue_deg, 225.0), _hue_dist(base.accent_hue_deg, 225.0))

        for pal in (warm, cool):
            self.assertLessEqual(_hue_dist(pal.dominant_hue_deg, base.dominant_hue_deg), 18.0 + 1e-6)
            self.assertLessEqual(_hue_dist(pal.accent_hue_deg, base.accent_hue_deg), 28.0 + 1e-6)

    def test_explicit_hue_bias_wins_over_warmth_and_wraps_circularly(self) -> None:
        feats = _features(dom_hue=350.0, acc_hue=355.0)
        pal = generate_palette(
            feats,
            is_dark=True,
            tint_strength="subtle",
            mood_bias={"hue_bias_deg": 20.0, "warmth": 0.0, "warmth_bias": -0.5},
        )
        # Crosses 0/360 boundary toward 20 deg instead of the long way around
        self.assertLess(_hue_dist(pal.dominant_hue_deg, 20.0), _hue_dist(350.0, 20.0))
        self.assertLess(_hue_dist(pal.accent_hue_deg, 20.0), _hue_dist(355.0, 20.0))
        self.assertLessEqual(_hue_dist(pal.dominant_hue_deg, 350.0), 18.0 + 1e-6)
        self.assertLessEqual(_hue_dist(pal.accent_hue_deg, 355.0), 28.0 + 1e-6)

    def test_wcag_contrast_and_chroma_cap_preserved_dark_and_light(self) -> None:
        feats = _features(sat=0.9, acc_chroma=0.2)
        extreme = {
            "hue_bias_deg": 300.0,
            "warmth": 1.0,
            "warmth_bias": 0.5,
            "energy": 1.0,
            "energy_bias": 0.5,
            "tint_boost": 0.5,
        }
        caps = {("subtle", True): 0.017, ("subtle", False): 0.014, ("balanced", True): 0.027, ("balanced", False): 0.021}
        for is_dark in (True, False):
            for strength in ("subtle", "balanced"):
                for bias in (self.WARM, self.COOL, extreme):
                    pal = generate_palette(feats, is_dark=is_dark, tint_strength=strength, mood_bias=bias)
                    self.assertGreaterEqual(contrast_ratio(pal.accent_fg, pal.window_bg), 4.5)
                    self.assertGreaterEqual(contrast_ratio(pal.accent_fg, pal.view_bg), 4.5)
                    self.assertGreaterEqual(contrast_ratio(pal.link_fg, pal.view_bg), 4.5)
                    self.assertGreaterEqual(contrast_ratio(pal.selection_fg, pal.accent_bg), 4.5)
                    cap = caps[(strength, is_dark)]
                    for bg in (pal.window_bg, pal.view_bg, pal.header_bg):
                        self.assertLessEqual(rgb255_to_oklch(bg)[1], cap)

    def test_energy_modulates_accent_chroma_gently(self) -> None:
        feats = _features(acc_chroma=0.11)
        base = generate_palette(feats, is_dark=True, tint_strength="balanced")
        hi = generate_palette(feats, is_dark=True, tint_strength="balanced", mood_bias={"energy": 1.0, "energy_bias": 0.5})
        lo = generate_palette(feats, is_dark=True, tint_strength="balanced", mood_bias={"energy": 0.0, "energy_bias": -0.5})
        c_base = rgb255_to_oklch(base.accent_bg)[1]
        c_hi = rgb255_to_oklch(hi.accent_bg)[1]
        c_lo = rgb255_to_oklch(lo.accent_bg)[1]
        self.assertGreaterEqual(c_hi + 1e-3, c_base)
        self.assertLessEqual(c_lo - 1e-3, c_base)
        self.assertLessEqual(c_hi - c_lo, 0.04)

    def test_tint_off_keeps_neutral_surfaces_pure_breeze(self) -> None:
        feats = _features(sat=0.9, acc_chroma=0.2)
        for is_dark in (True, False):
            base = generate_palette(feats, is_dark=is_dark, tint_strength="off")
            pal = generate_palette(
                feats,
                is_dark=is_dark,
                tint_strength="off",
                mood_bias={**self.WARM, "tint_boost": 0.5, "energy_bias": 0.5},
            )
            self.assertEqual(pal.window_bg, base.window_bg)
            self.assertEqual(pal.view_bg, base.view_bg)
            self.assertEqual(pal.header_bg, base.header_bg)
            for key, rgb in base.overrides.items():
                if key[1] in ("BackgroundNormal", "BackgroundAlternate") and key[0] not in (
                    "[Colors:Selection]",
                    "[Colors:Button]",
                ):
                    self.assertEqual(pal.overrides[key], rgb, key)
            self.assertGreaterEqual(contrast_ratio(pal.accent_fg, pal.window_bg), 4.5)
            self.assertGreaterEqual(contrast_ratio(pal.selection_fg, pal.accent_bg), 4.5)

    def test_invalid_mood_values_are_ignored_safely(self) -> None:
        feats = _features()
        base = generate_palette(feats, is_dark=True, tint_strength="subtle")
        junk = generate_palette(
            feats,
            is_dark=True,
            tint_strength="subtle",
            mood_bias={"hue_bias_deg": "nope", "warmth": None, "energy": float("nan"), "tint_boost": True},
        )
        self.assertEqual(base, junk)


class TestMusicRecommender(unittest.TestCase):
    CALM = {"energy": 0.1, "valence": 0.3}
    HIGH = {"energy": 0.95, "valence": 0.85}

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = AuraDB(Path(self.tmp.name) / "state.db")
        self.cfg = AuraConfig()
        self.day_state = SolarState(
            phase="day",
            is_dark=False,
            target_luma_range=(0.38, 0.88),
            next_transition_at=None,
            next_transition_label="Sunset 18:00",
            source="test",
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_none_mood_target_is_unchanged(self) -> None:
        feats = _features(sat=0.7, busy=0.8)
        self.assertEqual(_score(feats), _score(feats, mood=None))
        self.assertEqual(_score(feats), _score(feats, mood={}))

    def test_calm_prefers_quiet_and_high_energy_prefers_vivid_busy(self) -> None:
        quiet = _features(sat=0.2, busy=0.1)
        vivid = _features(sat=0.75, busy=0.8)
        self.assertGreater(_score(quiet, mood=self.CALM), _score(vivid, mood=self.CALM))
        self.assertGreater(_score(vivid, mood=self.HIGH), _score(quiet, mood=self.HIGH))

    def test_hue_proximity_uses_circular_distance_and_ignores_unsaturated(self) -> None:
        near = _features(sat=0.4, dom_hue=355.0)
        far = _features(sat=0.4, dom_hue=180.0)
        mood = {"energy": 0.5, "valence": 0.5, "hue_bias_deg": 10.0}
        self.assertGreater(_score(near, mood=mood), _score(far, mood=mood))
        gray = _features(sat=0.02, dom_hue=180.0)
        gray_no_hue = _score(gray, mood={"energy": 0.5, "valence": 0.5})
        self.assertAlmostEqual(_score(gray, mood=mood), gray_no_hue, places=6)

    def test_keyword_and_motif_overlap_bonus(self) -> None:
        feats = _features(sat=0.4, busy=0.3)
        mood = {"energy": 0.5, "valence": 0.5, "keywords": ["neon"], "visual_motifs": ["city"]}
        hit = _score(feats, mood=mood, title="Neon city rain", tags=["night"])
        miss = _score(feats, mood=mood, title="Quiet meadow", tags=["flowers"])
        self.assertGreater(hit, miss)

    def test_mood_bonus_is_bounded_and_solar_luma_stays_dominant(self) -> None:
        extreme = {
            "energy": 1.0,
            "valence": 1.0,
            "hue_bias_deg": 120.0,
            "keywords": ["a1", "b2", "c3", "d4", "e5", "f6"],
            "visual_motifs": ["g7", "h8"],
        }
        worst = {"energy": 0.0, "valence": 0.0, "hue_bias_deg": 300.0, "keywords": ["zzz"]}
        for feats in (_features(sat=0.8, busy=0.9, dom_hue=120.0), _features(sat=0.01, busy=0.0), _features(sat=0.9, busy=1.0)):
            base = _score(feats, title="a1 b2 c3 d4 e5 f6 g7 h8")
            for mood in (extreme, worst, self.CALM, self.HIGH):
                delta = _score(feats, mood=mood, title="a1 b2 c3 d4 e5 f6 g7 h8") - base
                self.assertLessEqual(delta, 0.65 + 1e-9)
                self.assertGreaterEqual(delta, -0.65 - 1e-9)

        # Perfect mood fit but wrong solar luma must lose to in-range luma with the worst mood fit
        too_dark_perfect = _features(luma=0.10, sat=0.2, busy=0.1)
        daylight_bad_mood = _features(luma=0.60, sat=0.9, busy=1.0)
        self.assertGreater(
            _score(daylight_bad_mood, mood=self.CALM),
            _score(too_dark_perfect, mood=self.CALM),
        )

    def _seed_pair(self, theme_id: int) -> tuple[dict, dict]:
        calm_wp = self.db.upsert_wallpaper(
            source="wallhaven",
            external_id="calm",
            url_full="https://x/calm.jpg",
            title="Misty lake",
            mean_luma=0.6,
            saturation=0.2,
            busyness=0.1,
            dominant_hue=210.0,
            width=2560,
            height=1600,
            phash=0x1111222233334444,
            tags=["lake", "mist"],
        )
        vivid_wp = self.db.upsert_wallpaper(
            source="openverse",
            external_id="vivid",
            url_full="https://x/vivid.jpg",
            title="Neon festival",
            mean_luma=0.6,
            saturation=0.8,
            busyness=0.85,
            dominant_hue=320.0,
            width=2560,
            height=1600,
            phash=0xF0E0D0C0B0A09080,
            tags=["neon", "crowd"],
        )
        for wp in (calm_wp, vivid_wp):
            self.db.link_wallpaper_theme(wp["id"], theme_id, "day", 1.2)
        return calm_wp, vivid_wp

    def test_music_kind_selection_follows_mood(self) -> None:
        base_theme = self.db.get_active_theme()
        music_theme = {**base_theme, "kind": "music"}
        calm_wp, vivid_wp = self._seed_pair(base_theme["id"])

        for seed in range(5):
            calm_pick = select_next_wallpaper(
                self.db, music_theme, self.day_state, self.cfg, now=1_000_000.0,
                rng=random.Random(seed), mood_target=self.CALM,
            )
            self.assertEqual(calm_pick.reason, "theme_fresh")
            self.assertEqual(calm_pick.wallpaper["id"], calm_wp["id"])

            vivid_pick = select_next_wallpaper(
                self.db, music_theme, self.day_state, self.cfg, now=1_000_000.0,
                rng=random.Random(seed), mood_target=self.HIGH,
            )
            self.assertEqual(vivid_pick.wallpaper["id"], vivid_wp["id"])

        # Keyword overlap can steer too
        kw = select_next_wallpaper(
            self.db, music_theme, self.day_state, self.cfg, now=1_000_000.0,
            rng=random.Random(0),
            mood_target={"energy": 0.5, "valence": 0.5, "keywords": ["lake", "mist"]},
        )
        self.assertEqual(kw.wallpaper["id"], calm_wp["id"])

    def test_custom_theme_without_mood_target_keeps_legacy_pool(self) -> None:
        theme = self.db.get_active_theme()
        calm_wp, vivid_wp = self._seed_pair(theme["id"])
        dec = select_next_wallpaper(self.db, theme, self.day_state, self.cfg, now=1_000_000.0, rng=random.Random(1))
        self.assertIn(dec.wallpaper["id"], (calm_wp["id"], vivid_wp["id"]))
        self.assertEqual(dec.reason, "theme_fresh")

    def test_discover_theme_accepts_mood_target(self) -> None:
        discover = self.db.activate_theme_by_slug_or_id("discover")
        assert discover is not None
        calm_wp, vivid_wp = self._seed_pair(discover["id"])
        calm_pick = select_next_wallpaper(
            self.db, discover, self.day_state, self.cfg, now=1_000_000.0,
            rng=random.Random(2), mood_target=self.CALM,
        )
        self.assertEqual(calm_pick.reason, "discover_fresh")
        self.assertEqual(calm_pick.wallpaper["id"], calm_wp["id"])
        vivid_pick = select_next_wallpaper(
            self.db, discover, self.day_state, self.cfg, now=1_000_000.0,
            rng=random.Random(2), mood_target=self.HIGH,
        )
        self.assertEqual(vivid_pick.wallpaper["id"], vivid_wp["id"])

    def test_favorites_theme_unaffected_by_mood_target(self) -> None:
        fav_theme = self.db.activate_theme_by_slug_or_id("favorites")
        assert fav_theme is not None
        dec = select_next_wallpaper(
            self.db, fav_theme, self.day_state, self.cfg, now=1_000_000.0, mood_target=self.CALM
        )
        self.assertIsNone(dec.wallpaper)
        self.assertEqual(dec.reason, "no_favorites")


class _FakeSession:
    def post(self, *args, **kwargs):  # pragma: no cover - offline path never posts
        raise AssertionError("network should not be used")


class TestMusicCurator(unittest.TestCase):
    MUSIC_STATE = {
        "is_music": True,
        "track": {"title": "Midnight City", "artist": "M83"},
        "mood": {"energy": 0.8, "valence": 0.6, "keywords": ["synth", "neon"]},
    }
    THEME = {"id": 3, "name": "Live Music", "kind": "music", "prompt": "city at night"}

    def _offline_llm(self) -> LLMClient:
        return LLMClient(AuraConfig(ollama_enabled=False, llm_provider="ollama"), SecretStore(allow_keyring=False))

    def _turn(self, llm: LLMClient, message: str, **kwargs):
        params = dict(
            user_message=message,
            theme=self.THEME,
            taste={},
            queries={},
            current_wp=None,
            current_image_jpeg=None,
            solar_phase="night",
            is_dark=True,
            chat_history=[],
            music_state=self.MUSIC_STATE,
            music_config={},
        )
        params.update(kwargs)
        return asyncio.run(run_curator_turn(llm, _FakeSession(), **params))

    def assert_schema(self, res: dict) -> None:
        for key in _LEGACY_CURATOR_KEYS + _NEW_CURATOR_KEYS:
            self.assertIn(key, res)
        self.assertIsInstance(res["music_overrides"], dict)
        self.assertIsInstance(res["save_theme_name"], str)
        self.assertIn(res["save_theme_mode"], ("", "snapshot", "linked"))
        self.assertIsInstance(res["ignore_current_source"], bool)

    def test_deterministic_warm_cool_energy_and_shift_overrides(self) -> None:
        llm = self._offline_llm()
        res = self._turn(llm, "make the accents warmer")
        self.assert_schema(res)
        self.assertGreater(res["music_overrides"]["warmth_bias"], 0.0)
        self.assertEqual(res["provider"], "deterministic")
        self.assertEqual(res["action"], "none")

        res = self._turn(llm, "cooler please")
        self.assertLess(res["music_overrides"]["warmth_bias"], 0.0)

        res = self._turn(llm, "more energetic")
        self.assertGreater(res["music_overrides"]["energy_bias"], 0.0)
        res = self._turn(llm, "calmer")
        self.assertLess(res["music_overrides"]["energy_bias"], 0.0)
        self.assertNotIn("shift_sensitivity", res["music_overrides"])

        res = self._turn(llm, "shift faster")
        self.assertGreater(res["music_overrides"]["shift_sensitivity"], 0.5)
        res = self._turn(llm, "be more reactive")
        self.assertGreater(res["music_overrides"]["shift_sensitivity"], 0.5)
        res = self._turn(llm, "slower")
        self.assertLess(res["music_overrides"]["shift_sensitivity"], 0.5)
        res = self._turn(llm, "keep it calm")
        self.assertLess(res["music_overrides"]["shift_sensitivity"], 0.5)

    def test_deterministic_overrides_accumulate_and_clamp(self) -> None:
        llm = self._offline_llm()
        res = self._turn(llm, "warmer", music_config={"music_overrides": {"warmth_bias": 0.45}})
        self.assertEqual(res["music_overrides"]["warmth_bias"], 0.5)

    def test_deterministic_override_solar(self) -> None:
        llm = self._offline_llm()
        self.assertIs(self._turn(llm, "ignore time of day")["music_overrides"]["override_solar"], True)
        self.assertIs(self._turn(llm, "follow music light")["music_overrides"]["override_solar"], True)
        self.assertIs(self._turn(llm, "follow time of day")["music_overrides"]["override_solar"], False)

    def test_deterministic_save_theme_snapshot_and_linked(self) -> None:
        llm = self._offline_llm()
        res = self._turn(llm, "save this as Late Night Drive")
        self.assert_schema(res)
        self.assertEqual(res["save_theme_name"], "Late Night Drive")
        self.assertEqual(res["save_theme_mode"], "snapshot")
        self.assertFalse(res["favorite_current"])
        self.assertEqual(res["action"], "none")

        res = self._turn(llm, "save vibe as Rainy Focus and follow the playlist")
        self.assertEqual(res["save_theme_name"], "Rainy Focus and follow the playlist")
        self.assertEqual(res["save_theme_mode"], "linked")

        res = self._turn(llm, "Save vibe as Sunday Album, follow this album")
        self.assertEqual(res["save_theme_name"], "Sunday Album")
        self.assertEqual(res["save_theme_mode"], "linked")

    def test_deterministic_ignore_current_source(self) -> None:
        llm = self._offline_llm()
        for phrase in ("this is not music", "ignore this channel", "stop syncing to this"):
            res = self._turn(llm, phrase)
            self.assert_schema(res)
            self.assertTrue(res["ignore_current_source"], phrase)
            self.assertEqual(res["action"], "none", phrase)
            self.assertEqual(res["music_overrides"], {})

    def test_visual_lens_steering_survives_music_phrases(self) -> None:
        llm = self._offline_llm()
        res = self._turn(llm, "show me rainy tokyo alleys and make it warmer")
        self.assert_schema(res)
        self.assertGreater(res["music_overrides"]["warmth_bias"], 0.0)
        self.assertEqual(res["action"], "refresh_picks")
        self.assertTrue(any(k in ("tokyo", "alleys", "rainy") for k in res["subject_boosts"]))
        self.assertNotIn("warmer", [s.lower() for s in res["subject_boosts"]])

    def test_non_music_context_keeps_legacy_behavior_and_new_keys(self) -> None:
        llm = self._offline_llm()
        res = asyncio.run(
            run_curator_turn(
                llm,
                _FakeSession(),
                user_message="calm lake with pines, warmer light",
                theme={"id": 1, "name": "lakes", "kind": "custom", "prompt": "mountain lake"},
                taste={},
                queries={},
                current_wp=None,
                current_image_jpeg=None,
                solar_phase="day",
                is_dark=False,
                chat_history=[],
            )
        )
        self.assert_schema(res)
        self.assertEqual(res["music_overrides"], {})
        self.assertEqual(res["save_theme_name"], "")
        self.assertEqual(res["save_theme_mode"], "")
        self.assertFalse(res["ignore_current_source"])

        # Non-reactive theme with active live music_state passed should still ignore music commands
        res_with_state = asyncio.run(
            run_curator_turn(
                llm,
                _FakeSession(),
                user_message="calm misty lakes, warmer, save as favorite",
                theme={"id": 1, "name": "lakes", "kind": "custom", "prompt": "alpine lakes"},
                taste={},
                queries={},
                current_wp=None,
                current_image_jpeg=None,
                solar_phase="day",
                is_dark=False,
                chat_history=[],
                music_state={"enabled": True, "active": True, "status": "listening"},
            )
        )
        self.assertEqual(res_with_state["music_overrides"], {})
        self.assertEqual(res_with_state["save_theme_name"], "")
        self.assertTrue(res_with_state["favorite_current"])

        # On active music theme, bare 'calm misty lakes' does not trigger slow sensitivity override
        res_bare_calm = self._turn(llm, "calm misty lakes")
        self.assertNotIn("shift_sensitivity", res_bare_calm["music_overrides"])
        self.assertEqual(res_bare_calm["action"], "refresh_picks")

    def test_mocked_llm_prompt_context_and_music_fields(self) -> None:
        llm = self._offline_llm()
        llm_reply = {
            "reply": "Neon alleys it is, and I'll keep the palette on the warm side.",
            "action": "refresh_picks",
            "reset_filters": False,
            "search_queries": {
                "day": ["neon alley rain"],
                "twilight": ["city dusk neon"],
                "night": ["neon street night rain"],
            },
            "aesthetic_rubric": ["cinematic"],
            "subject_boosts": ["neon", "alley"],
            "avoid_subjects": ["crowd"],
            "ban_current": False,
            "favorite_current": True,
            "music_overrides": {
                "warmth_bias": 9.0,
                "energy_bias": "-0.2",
                "shift_sensitivity": 0.7,
                "override_solar": True,
                "album_art_weight": 0.4,
                "bogus": 1,
            },
            "save_theme_name": "  Neon Nights  ",
            "save_theme_mode": "linked",
            "ignore_current_source": False,
        }
        chat = AsyncMock(return_value=(llm_reply, "gemini"))
        with patch.object(llm, "resolve_backend", return_value=("gemini", "m", "k")), patch.object(
            llm, "chat_json", chat
        ):
            res = self._turn(
                llm,
                "neon alleys please, save this as Neon Nights and keep following the playlist",
                music_config={"shift_sensitivity": 0.5},
            )

        self.assert_schema(res)
        self.assertEqual(res["provider"], "gemini")
        self.assertEqual(res["music_overrides"]["warmth_bias"], 0.5)
        self.assertEqual(res["music_overrides"]["energy_bias"], -0.2)
        self.assertEqual(res["music_overrides"]["shift_sensitivity"], 0.7)
        self.assertIs(res["music_overrides"]["override_solar"], True)
        self.assertEqual(res["music_overrides"]["album_art_weight"], 0.4)
        self.assertNotIn("bogus", res["music_overrides"])
        self.assertEqual(res["save_theme_name"], "Neon Nights")
        self.assertEqual(res["save_theme_mode"], "linked")
        self.assertFalse(res["favorite_current"])
        self.assertFalse(res["ignore_current_source"])

        kwargs = chat.await_args.kwargs
        system_prompt = kwargs["system_prompt"]
        for needle in ("LIVE MUSIC", "music_overrides", "warmth_bias", "energy_bias", "shift_sensitivity",
                       "override_solar", "album_art_weight", "save_theme_name", "snapshot", "linked",
                       "ignore_current_source"):
            self.assertIn(needle, system_prompt)
        user_content = kwargs["messages"][-1]["content"]
        ctx = json.loads(user_content.split("Current Aura state (JSON):\n", 1)[1])
        self.assertEqual(ctx["music_state"]["track"]["title"], "Midnight City")
        self.assertEqual(ctx["music_config"]["shift_sensitivity"], 0.5)
        self.assertEqual(ctx["theme_kind"], "music")

    def test_mocked_llm_ignore_source_forces_no_action_and_fills_from_fallback(self) -> None:
        llm = self._offline_llm()
        chat = AsyncMock(return_value=({"reply": "Okay.", "action": "refresh_picks"}, "ollama"))
        with patch.object(llm, "resolve_backend", return_value=("ollama", "m", None)), patch.object(
            llm, "chat_json", chat
        ):
            res = self._turn(llm, "ignore this channel, it's not music")
        self.assert_schema(res)
        self.assertTrue(res["ignore_current_source"])
        self.assertEqual(res["action"], "none")

        # Deterministic phrases still populate overrides when the LLM omits them
        with patch.object(llm, "resolve_backend", return_value=("ollama", "m", None)), patch.object(
            llm, "chat_json", AsyncMock(return_value=({"reply": "Sure."}, "ollama"))
        ):
            res2 = self._turn(llm, "calmer and slower")
        self.assertLess(res2["music_overrides"]["energy_bias"], 0.0)
        self.assertLess(res2["music_overrides"]["shift_sensitivity"], 0.5)

    def test_mocked_llm_without_music_context_has_no_music_section(self) -> None:
        llm = self._offline_llm()
        chat = AsyncMock(return_value=({"reply": "ok", "action": "none", "music_overrides": {"warmth_bias": 0.3},
                                        "save_theme_name": "X", "ignore_current_source": True}, "ollama"))
        with patch.object(llm, "resolve_backend", return_value=("ollama", "m", None)), patch.object(
            llm, "chat_json", chat
        ):
            res = asyncio.run(
                run_curator_turn(
                    llm,
                    _FakeSession(),
                    user_message="alpine lake",
                    theme={"id": 1, "name": "lakes", "kind": "custom", "prompt": "alpine lake"},
                    taste={},
                    queries={},
                    current_wp=None,
                    current_image_jpeg=None,
                    solar_phase="day",
                    is_dark=False,
                    chat_history=[],
                )
            )
        self.assertNotIn("LIVE MUSIC", chat.await_args.kwargs["system_prompt"])
        self.assert_schema(res)
        self.assertEqual(res["music_overrides"], {})
        self.assertEqual(res["save_theme_name"], "")
        self.assertFalse(res["ignore_current_source"])


if __name__ == "__main__":
    unittest.main()
