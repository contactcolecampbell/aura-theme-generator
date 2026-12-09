"""Unit tests for aura.app_themes: T3 Code, Obsidian, Brave policy and Alacritty sync helpers.

Everything runs in temporary directories (stdlib ``unittest`` only); nothing here touches real
host files such as /etc/brave, ~/.t3, ~/.config or the Obsidian vault.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from aura.app_themes import (
    OBSIDIAN_TRANSITION_SELECTORS,
    T3_COLOR_ROLES,
    brave_policy_status,
    build_t3_theme_dict,
    clear_alacritty_theme,
    clear_brave_policy,
    refresh_brave_policy,
    remove_obsidian_snippet,
    remove_t3_theme,
    rgb255_to_hsl,
    select_brave_seed_hex,
    write_brave_policy,
    write_obsidian_snippet,
    write_t3_theme,
)
from aura.imaging import ImageFeatures
from aura.palette import AdaptivePalette, contrast_ratio, generate_palette, rgb255_to_hex

REAL_ACCESS = os.access


def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    assert len(value) == 6, value
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def _features(
    *,
    mean_luma: float = 0.45,
    dominant_hue: float = 215.0,
    accent_hue: float = 35.0,
    accent_chroma: float = 0.14,
    saturation: float = 0.5,
) -> ImageFeatures:
    return ImageFeatures(
        width=1920,
        height=1080,
        phash=0x1234ABCD,
        mean_luma=mean_luma,
        p90_luma=min(1.0, mean_luma + 0.25),
        saturation=saturation,
        busyness=0.3,
        dominant_hue_deg=dominant_hue,
        accent_hue_deg=accent_hue,
        accent_chroma=accent_chroma,
        swatches_hex=["#223344", "#556677", "#88aacc", "#ddaa44", "#f0e0d0"],
    )


def _palette(is_dark: bool, **kwargs: float) -> AdaptivePalette:
    return generate_palette(_features(**kwargs), is_dark=is_dark, tint_strength="balanced")


# A spread of wallpaper looks so the contrast guarantees are not tested on a single palette.
FEATURE_VARIANTS: list[dict[str, float]] = [
    {},
    {"dominant_hue": 10.0, "accent_hue": 200.0, "accent_chroma": 0.2, "saturation": 0.9},
    {"dominant_hue": 120.0, "accent_hue": 300.0, "accent_chroma": 0.04, "saturation": 0.1},
    {"mean_luma": 0.1, "dominant_hue": 260.0, "accent_hue": 80.0},
    {"mean_luma": 0.8, "dominant_hue": 60.0, "accent_hue": 330.0, "accent_chroma": 0.18},
]


class TestBuildT3ThemeDict(unittest.TestCase):
    def test_top_level_shape_for_dark_and_light(self) -> None:
        for is_dark in (True, False):
            with self.subTest(is_dark=is_dark):
                pal = _palette(is_dark)
                theme = build_t3_theme_dict(pal)
                self.assertEqual(
                    set(theme), {"name", "appearance", "canvas", "accent", "colors", "css"}
                )
                self.assertEqual(theme["name"], "Aura")
                self.assertEqual(theme["appearance"], "dark" if is_dark else "light")
                self.assertEqual(theme["canvas"], pal.window_bg_hex)
                self.assertEqual(theme["accent"], pal.accent_hex)
                colors = theme["colors"]
                for key in (
                    "surface",
                    "text",
                    "accent",
                    "accentForeground",
                    "sidebar",
                    "sidebarForeground",
                    "terminalBackground",
                    "terminalForeground",
                ):
                    self.assertIn(key, colors)
                for value in colors.values():
                    self.assertRegex(value, r"^#[0-9a-fA-F]{6}$")
                # Must be serialisable as-is, T3 Code reads it as JSON.
                json.dumps(theme)

    def test_zero_transition_keeps_only_the_approve_button_css(self) -> None:
        for is_dark in (True, False):
            theme = build_t3_theme_dict(_palette(is_dark), transition_ms=0)
            self.assertNotIn("transition", theme["css"])
            self.assertIn('[data-v2-item-type="approval_request"]', theme["css"])
            self.assertIn("background: var(--primary)", theme["css"])

    def test_css_uses_linear_transition_on_stable_selectors_without_imports(self) -> None:
        theme = build_t3_theme_dict(_palette(True), transition_ms=900)
        css = theme["css"]
        self.assertIn("html[data-theme-id]", css)
        self.assertIn("--app-theme-canvas 900ms steps(14)", css)
        self.assertIn("--app-theme-text 900ms steps(14)", css)
        self.assertNotIn("ease", css)
        self.assertNotIn("@import", css)
        for role in T3_COLOR_ROLES:
            self.assertIn(f"@property --app-theme-{role} ", css)

    def test_default_transition_is_1500ms(self) -> None:
        css = build_t3_theme_dict(_palette(False))["css"]
        self.assertIn("--app-theme-canvas 1500ms steps(22)", css)

    def test_flip_fades_backgrounds_and_swaps_text_halfway(self) -> None:
        css = build_t3_theme_dict(_palette(True), transition_ms=15000, flip=True)["css"]
        self.assertIn("--app-theme-canvas 15000ms steps(225)", css)
        self.assertIn("--app-theme-text 1000ms linear 7000ms", css)
        self.assertIn("--app-theme-sidebar-foreground 1000ms linear 7000ms", css)

    def test_text_contrast_meets_wcag_aa(self) -> None:
        for is_dark in (True, False):
            for idx, variant in enumerate(FEATURE_VARIANTS):
                with self.subTest(is_dark=is_dark, variant=idx):
                    theme = build_t3_theme_dict(_palette(is_dark, **variant))
                    colors = theme["colors"]
                    canvas = _hex_to_rgb(theme["canvas"])
                    surface = _hex_to_rgb(colors["surface"])
                    text = _hex_to_rgb(colors["text"])
                    self.assertGreaterEqual(contrast_ratio(text, canvas), 4.5)
                    self.assertGreaterEqual(contrast_ratio(text, surface), 4.5)
                    self.assertGreaterEqual(
                        contrast_ratio(
                            _hex_to_rgb(colors["sidebarForeground"]),
                            _hex_to_rgb(colors["sidebar"]),
                        ),
                        4.5,
                    )
                    self.assertGreaterEqual(
                        contrast_ratio(
                            _hex_to_rgb(colors["accentForeground"]),
                            _hex_to_rgb(colors["accent"]),
                        ),
                        4.5,
                    )


class TestT3ThemeFiles(unittest.TestCase):
    def test_write_returns_none_when_themes_dir_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "no-such-themes"
            self.assertIsNone(write_t3_theme(_palette(True), missing))
            self.assertFalse(missing.exists())  # never creates T3's own directory

    def test_write_creates_valid_json_in_existing_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            themes = Path(tmp)
            pal = _palette(False)
            target = write_t3_theme(pal, themes)
            self.assertEqual(target, themes / "aura.json")
            data = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(data, build_t3_theme_dict(pal))
            self.assertEqual(data["appearance"], "light")
            # The atomic write leaves no temp file behind.
            self.assertEqual([p.name for p in themes.iterdir()], ["aura.json"])

    def test_write_honours_transition_and_theme_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            themes = Path(tmp)
            target = write_t3_theme(_palette(True), themes, theme_id="mine", transition_ms=0)
            self.assertEqual(target, themes / "mine.json")
            self.assertNotIn("transition", json.loads(target.read_text(encoding="utf-8"))["css"])

    def test_theme_id_cannot_escape_the_themes_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            themes = Path(tmp) / "themes"
            themes.mkdir()
            target = write_t3_theme(_palette(True), themes, theme_id="../../evil/x")
            assert target is not None
            self.assertEqual(target.parent, themes)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["themes"])

    def test_remove_deletes_only_aura_theme_then_reports_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            themes = Path(tmp)
            write_t3_theme(_palette(True), themes)
            (themes / "omarchy.json").write_text('{"name": "Omarchy"}\n', encoding="utf-8")

            self.assertTrue(remove_t3_theme(themes))
            self.assertFalse((themes / "aura.json").exists())
            self.assertFalse(remove_t3_theme(themes))
            self.assertEqual(
                (themes / "omarchy.json").read_text(encoding="utf-8"), '{"name": "Omarchy"}\n'
            )

    def test_remove_with_missing_dir_is_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(remove_t3_theme(Path(tmp) / "nope"))


class TestRgb255ToHsl(unittest.TestCase):
    def test_pure_red(self) -> None:
        self.assertEqual(rgb255_to_hsl((255, 0, 0)), (0, 100, 50))

    def test_gray_has_zero_saturation(self) -> None:
        h, s, lightness = rgb255_to_hsl((128, 128, 128))
        self.assertEqual(s, 0)
        self.assertEqual(h, 0)
        self.assertEqual(lightness, 50)

    def test_teal(self) -> None:
        self.assertEqual(rgb255_to_hsl((0, 128, 128)), (180, 100, 25))

    def test_black_and_white_extremes(self) -> None:
        self.assertEqual(rgb255_to_hsl((0, 0, 0)), (0, 0, 0))
        self.assertEqual(rgb255_to_hsl((255, 255, 255)), (0, 0, 100))


class TestObsidianSnippet(unittest.TestCase):
    def _vault(self, tmp: str, appearance: dict | None = None) -> Path:
        vault = Path(tmp) / "vault"
        (vault / ".obsidian").mkdir(parents=True)
        if appearance is not None:
            (vault / ".obsidian" / "appearance.json").write_text(
                json.dumps(appearance), encoding="utf-8"
            )
        return vault

    def _appearance(self, vault: Path) -> dict:
        return json.loads((vault / ".obsidian" / "appearance.json").read_text(encoding="utf-8"))

    def test_write_returns_none_without_obsidian_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plain-folder"
            plain.mkdir()
            self.assertIsNone(write_obsidian_snippet(_palette(True), plain))
            self.assertFalse((plain / ".obsidian").exists())
            self.assertIsNone(write_obsidian_snippet(_palette(True), Path(tmp) / "missing"))

    def test_write_scopes_css_to_theme_and_enables_snippet(self) -> None:
        for is_dark in (True, False):
            with self.subTest(is_dark=is_dark), tempfile.TemporaryDirectory() as tmp:
                vault = self._vault(tmp, {"showRibbon": True, "enabledCssSnippets": ["custom"]})
                pal = _palette(is_dark)
                target = write_obsidian_snippet(pal, vault)
                self.assertEqual(target, vault / ".obsidian" / "snippets" / "aura.css")
                css = target.read_text(encoding="utf-8")

                scope, other = (
                    ("body.theme-dark", "body.theme-light")
                    if is_dark
                    else ("body.theme-light", "body.theme-dark")
                )
                self.assertIn(f"{scope} {{", css)
                self.assertNotIn(other, css)
                for token in (
                    "--accent-h:",
                    "--accent-s:",
                    "--accent-l:",
                    "--background-primary:",
                ):
                    self.assertIn(token, css)
                h, s, lightness = rgb255_to_hsl(pal.accent_bg)
                self.assertIn(f"--accent-h: {h};", css)
                self.assertIn(f"--accent-s: {s}%;", css)
                self.assertIn(f"--accent-l: {lightness}%;", css)
                self.assertIn(f"--background-primary: {rgb255_to_hex(pal.view_bg)};", css)
                self.assertIn("transition: background-color 1500ms linear", css)
                self.assertIn("border-color 1500ms linear", css)
                for selector in OBSIDIAN_TRANSITION_SELECTORS:
                    self.assertIn(selector, css)
                self.assertNotIn("@import", css)

                data = self._appearance(vault)
                self.assertIs(data["showRibbon"], True)
                self.assertEqual(data["enabledCssSnippets"], ["custom", "aura"])

    def test_write_twice_does_not_duplicate_snippet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = self._vault(tmp, {"showRibbon": True, "enabledCssSnippets": ["custom"]})
            write_obsidian_snippet(_palette(True), vault)
            write_obsidian_snippet(_palette(True, dominant_hue=10.0), vault)
            data = self._appearance(vault)
            self.assertEqual(data["enabledCssSnippets"].count("aura"), 1)
            self.assertEqual(data["enabledCssSnippets"], ["custom", "aura"])
            self.assertIs(data["showRibbon"], True)

    def test_zero_transition_omits_transition_css(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = self._vault(tmp, {})
            target = write_obsidian_snippet(_palette(True), vault, transition_ms=0)
            assert target is not None
            self.assertNotIn("transition", target.read_text(encoding="utf-8"))

    def test_creates_appearance_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = self._vault(tmp)
            write_obsidian_snippet(_palette(True), vault)
            self.assertEqual(self._appearance(vault), {"enabledCssSnippets": ["aura"]})

    def test_enable_in_appearance_false_leaves_appearance_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = self._vault(tmp, {"showRibbon": False})
            write_obsidian_snippet(_palette(True), vault, enable_in_appearance=False)
            self.assertEqual(self._appearance(vault), {"showRibbon": False})
            self.assertTrue((vault / ".obsidian" / "snippets" / "aura.css").exists())

    def test_unreadable_appearance_is_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = self._vault(tmp)
            appearance = vault / ".obsidian" / "appearance.json"
            appearance.write_text("{not json", encoding="utf-8")
            target = write_obsidian_snippet(_palette(True), vault)
            self.assertIsNotNone(target)
            self.assertEqual(appearance.read_text(encoding="utf-8"), "{not json")

    def test_remove_disables_and_deletes_then_reports_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = self._vault(tmp, {"showRibbon": True, "enabledCssSnippets": ["custom"]})
            write_obsidian_snippet(_palette(True), vault)
            custom = vault / ".obsidian" / "snippets" / "custom.css"
            custom.write_text("/* mine */\n", encoding="utf-8")

            self.assertTrue(remove_obsidian_snippet(vault))
            data = self._appearance(vault)
            self.assertEqual(data["enabledCssSnippets"], ["custom"])
            self.assertIs(data["showRibbon"], True)
            self.assertNotIn("aura", data["enabledCssSnippets"])
            self.assertFalse((vault / ".obsidian" / "snippets" / "aura.css").exists())
            self.assertTrue(custom.exists())

            self.assertFalse(remove_obsidian_snippet(vault))

    def test_remove_without_vault_is_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(remove_obsidian_snippet(Path(tmp) / "missing"))


class TestBravePolicy(unittest.TestCase):
    def test_select_seed_hex(self) -> None:
        pal = _palette(True)
        self.assertEqual(select_brave_seed_hex(pal, "surface"), pal.window_bg_hex)
        self.assertEqual(select_brave_seed_hex(pal, "accent"), pal.accent_hex)
        self.assertEqual(select_brave_seed_hex(pal), pal.window_bg_hex)
        self.assertEqual(select_brave_seed_hex(pal, "nonsense"), pal.window_bg_hex)
        self.assertNotEqual(pal.window_bg_hex, pal.accent_hex)

    def test_write_merges_browser_theme_color_preserving_other_policies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / "managed" / "aura-theme.json"
            policy.parent.mkdir()
            policy.write_text(json.dumps({"OtherPolicy": True}), encoding="utf-8")
            pal = _palette(True)

            ok, detail = write_brave_policy(pal, policy)
            self.assertTrue(ok)
            self.assertEqual(detail, pal.window_bg_hex)
            self.assertEqual(
                json.loads(policy.read_text(encoding="utf-8")),
                {"OtherPolicy": True, "BrowserThemeColor": pal.window_bg_hex},
            )

            ok, detail = write_brave_policy(pal, policy, seed="accent")
            self.assertTrue(ok)
            self.assertEqual(detail, pal.accent_hex)
            data = json.loads(policy.read_text(encoding="utf-8"))
            self.assertEqual(data["BrowserThemeColor"], pal.accent_hex)
            self.assertIs(data["OtherPolicy"], True)

    def test_write_creates_missing_file_and_parent_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / "a" / "b" / "aura-theme.json"
            ok, _ = write_brave_policy(_palette(False), policy)
            self.assertTrue(ok)
            self.assertIn("BrowserThemeColor", json.loads(policy.read_text(encoding="utf-8")))

    def test_write_replaces_corrupt_policy_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / "aura-theme.json"
            policy.write_text("[1, 2, 3]", encoding="utf-8")
            ok, _ = write_brave_policy(_palette(True), policy)
            self.assertTrue(ok)
            self.assertEqual(list(json.loads(policy.read_text(encoding="utf-8"))), ["BrowserThemeColor"])

    def test_write_in_place_when_parent_is_read_only_but_file_is_writable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / "aura-theme.json"
            policy.write_text(json.dumps({"OtherPolicy": 1}), encoding="utf-8")
            pal = _palette(True)

            def fake_access(path, mode, *args, **kwargs):  # type: ignore[no-untyped-def]
                if Path(path) == policy.parent:
                    return False
                if Path(path) == policy:
                    return True
                return REAL_ACCESS(path, mode, *args, **kwargs)

            with patch("aura.app_themes.os.access", side_effect=fake_access):
                ok, detail = write_brave_policy(pal, policy)

            self.assertTrue(ok, detail)
            self.assertEqual(detail, pal.window_bg_hex)
            self.assertEqual(
                json.loads(policy.read_text(encoding="utf-8")),
                {"OtherPolicy": 1, "BrowserThemeColor": pal.window_bg_hex},
            )
            # In-place write: no atomic temp file was created next to the policy.
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["aura-theme.json"])

    def test_unwritable_policy_returns_false_with_message_and_never_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / "aura-theme.json"
            policy.write_text("{}\n", encoding="utf-8")
            with patch("aura.app_themes.os.access", return_value=False):
                ok, msg = write_brave_policy(_palette(True), policy)
            self.assertFalse(ok)
            self.assertIn("Cannot write Brave policy file", msg)
            self.assertIn(str(policy), msg)
            self.assertEqual(policy.read_text(encoding="utf-8"), "{}\n")

            # Same when the file does not exist and the folder is read-only.
            missing = Path(tmp) / "new.json"
            with patch("aura.app_themes.os.access", return_value=False):
                ok, msg = write_brave_policy(_palette(True), missing)
            self.assertFalse(ok)
            self.assertIsInstance(msg, str)
            self.assertFalse(missing.exists())

    def test_status_reports_exists_writable_and_current_color(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / "aura-theme.json"

            status = brave_policy_status(policy)
            self.assertFalse(status["exists"])
            self.assertTrue(status["writable"])  # a new file could be created in the folder
            self.assertIsNone(status["current_color"])
            self.assertEqual(status["path"], str(policy))

            policy.write_text(
                json.dumps({"BrowserThemeColor": "#102030", "OtherPolicy": True}), encoding="utf-8"
            )
            status = brave_policy_status(policy)
            self.assertTrue(status["exists"])
            self.assertTrue(status["writable"])
            self.assertEqual(status["current_color"], "#102030")

            policy.write_text("{}\n", encoding="utf-8")
            self.assertIsNone(brave_policy_status(policy)["current_color"])

            with patch("aura.app_themes.os.access", return_value=False):
                self.assertFalse(brave_policy_status(policy)["writable"])

    def test_clear_removes_only_browser_theme_color(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / "aura-theme.json"
            policy.write_text(
                json.dumps({"BrowserThemeColor": "#102030", "OtherPolicy": True}), encoding="utf-8"
            )
            self.assertTrue(clear_brave_policy(policy))
            self.assertEqual(json.loads(policy.read_text(encoding="utf-8")), {"OtherPolicy": True})
            self.assertFalse(clear_brave_policy(policy))  # nothing left to clear
            self.assertEqual(json.loads(policy.read_text(encoding="utf-8")), {"OtherPolicy": True})

    def test_clear_leaves_empty_object_and_never_unlinks_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / "aura-theme.json"
            policy.write_text(json.dumps({"BrowserThemeColor": "#102030"}), encoding="utf-8")
            with patch.object(Path, "unlink", side_effect=AssertionError("must not unlink")):
                self.assertTrue(clear_brave_policy(policy))
            self.assertTrue(policy.exists())
            self.assertEqual(policy.read_text(encoding="utf-8"), "{}\n")

    def test_clear_missing_or_unreadable_file_is_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(clear_brave_policy(Path(tmp) / "absent.json"))
            bad = Path(tmp) / "bad.json"
            bad.write_text("not json", encoding="utf-8")
            self.assertFalse(clear_brave_policy(bad))
            self.assertEqual(bad.read_text(encoding="utf-8"), "not json")

    def test_clear_returns_false_instead_of_raising_when_unwritable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / "aura-theme.json"
            policy.write_text(json.dumps({"BrowserThemeColor": "#102030"}), encoding="utf-8")
            with patch("aura.app_themes.os.access", return_value=False):
                self.assertFalse(clear_brave_policy(policy))
            self.assertIn("BrowserThemeColor", json.loads(policy.read_text(encoding="utf-8")))


class TestRefreshBravePolicy(unittest.TestCase):
    def test_returns_false_without_spawning_when_brave_not_running(self) -> None:
        async def _run() -> bool:
            spawn = AsyncMock()
            with patch("aura.app_themes.is_brave_running", return_value=False), patch(
                "aura.app_themes.asyncio.create_subprocess_exec", spawn
            ):
                result = await refresh_brave_policy()
            spawn.assert_not_called()
            return result

        self.assertFalse(asyncio.run(_run()))

    def test_runs_refresh_flag_when_brave_is_running(self) -> None:
        async def _run() -> tuple[bool, AsyncMock]:
            proc = MagicMock()
            proc.returncode = 0
            proc.wait = AsyncMock(return_value=0)
            spawn = AsyncMock(return_value=proc)
            with patch("aura.app_themes.is_brave_running", return_value=True), patch(
                "aura.app_themes.asyncio.create_subprocess_exec", spawn
            ):
                result = await refresh_brave_policy()
            return result, spawn

        result, spawn = asyncio.run(_run())
        self.assertTrue(result)
        spawn.assert_awaited_once()
        args = spawn.await_args.args
        self.assertEqual(args[0], "brave")
        self.assertIn("--refresh-platform-policy", args)

    def test_custom_binary_and_nonzero_exit(self) -> None:
        async def _run() -> tuple[bool, AsyncMock]:
            proc = MagicMock()
            proc.returncode = 1
            proc.wait = AsyncMock(return_value=1)
            spawn = AsyncMock(return_value=proc)
            with patch("aura.app_themes.is_brave_running", return_value=True), patch(
                "aura.app_themes.asyncio.create_subprocess_exec", spawn
            ):
                result = await refresh_brave_policy("brave-browser")
            return result, spawn

        result, spawn = asyncio.run(_run())
        self.assertFalse(result)
        self.assertEqual(spawn.await_args.args[0], "brave-browser")

    def test_launch_failure_returns_false(self) -> None:
        async def _run() -> bool:
            with patch("aura.app_themes.is_brave_running", return_value=True), patch(
                "aura.app_themes.asyncio.create_subprocess_exec",
                AsyncMock(side_effect=FileNotFoundError("brave")),
            ):
                return await refresh_brave_policy()

        self.assertFalse(asyncio.run(_run()))


class TestClearAlacrittyTheme(unittest.TestCase):
    def test_writes_disabled_marker_and_keeps_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "cfg" / "alacritty-theme.toml"
            target.parent.mkdir()
            target.write_text("[colors.primary]\nbackground = '#000000'\n", encoding="utf-8")

            returned = clear_alacritty_theme(target)
            self.assertEqual(returned, target)
            self.assertTrue(target.exists())
            self.assertEqual(target.read_text(encoding="utf-8"), "# Aura Alacritty sync disabled\n")

    def test_creates_missing_parent_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "new" / "dir" / "alacritty-theme.toml"
            clear_alacritty_theme(target)
            self.assertEqual(target.read_text(encoding="utf-8"), "# Aura Alacritty sync disabled\n")


if __name__ == "__main__":
    unittest.main()
