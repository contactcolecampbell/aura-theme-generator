"""Unit tests for dHash perceptual hashing, OKLCH math, subtle tinting, and KDE .colors output."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import numpy as np
from PIL import Image

from aura.db import hamming_distance64
from aura.imaging import analyze_image, compute_dhash64
from aura.palette import (
    contrast_ratio,
    ease_in_out_sine,
    generate_palette,
    interpolate_palette,
    interpolate_rgb255_oklch,
    oklch_to_rgb255,
    palette_distance,
    parse_kde_colors_file,
    render_kde_colors,
    rgb255_to_oklch,
)
from aura.plasma import apply_color_scheme_transition, compute_ambient_drift_steps


class TestImagingAndPalette(unittest.TestCase):
    def _make_gradient_image(self, r0: int, g0: int, b0: int, r1: int, g1: int, b1: int) -> Image.Image:
        w, h = 320, 200
        x = np.linspace(0.0, 1.0, w)[None, :, None]
        y = np.linspace(0.0, 1.0, h)[:, None, None]
        t = 0.65 * x + 0.35 * y
        c0 = np.array([r0, g0, b0], dtype=np.float64)[None, None, :]
        c1 = np.array([r1, g1, b1], dtype=np.float64)[None, None, :]
        arr = np.clip(c0 * (1.0 - t) + c1 * t, 0, 255).astype(np.uint8)
        return Image.fromarray(arr, mode="RGB")

    def test_dhash_stability_and_separation(self) -> None:
        img = self._make_gradient_image(15, 35, 90, 220, 160, 70)
        h1 = compute_dhash64(img)
        resized = img.resize((160, 100), Image.Resampling.BICUBIC)
        h2 = compute_dhash64(resized)
        self.assertLessEqual(hamming_distance64(h1, h2), 4)

        distinct = self._make_gradient_image(240, 240, 240, 10, 10, 20)
        h3 = compute_dhash64(distinct)
        self.assertGreater(hamming_distance64(h1, h3), 10)

    def test_oklch_round_trip(self) -> None:
        for rgb in ((61, 174, 233), (218, 68, 83), (39, 174, 96), (32, 35, 38), (239, 240, 241)):
            L, C, H = rgb255_to_oklch(rgb)
            reconstructed = oklch_to_rgb255(L, C, H)
            for c_a, c_b in zip(rgb, reconstructed):
                self.assertLessEqual(abs(c_a - c_b), 2)

    def test_subtle_surface_chroma_cap_and_wcag_contrast(self) -> None:
        # Vivid neon cyberpunk-like image
        vivid = self._make_gradient_image(255, 20, 160, 10, 220, 255)
        feats = analyze_image(vivid)
        self.assertEqual(len(feats.swatches_hex), 5)

        for is_dark in (True, False):
            pal = generate_palette(feats, is_dark=is_dark, tint_strength="subtle")
            _, win_C, _ = rgb255_to_oklch(pal.window_bg)
            _, view_C, _ = rgb255_to_oklch(pal.view_bg)
            self.assertLessEqual(win_C, 0.0155)
            self.assertLessEqual(view_C, 0.0155)

            self.assertGreaterEqual(contrast_ratio(pal.accent_fg, pal.window_bg), 4.5)
            self.assertGreaterEqual(contrast_ratio(pal.link_fg, pal.view_bg), 4.5)
            self.assertGreaterEqual(contrast_ratio(pal.selection_fg, pal.accent_bg), 4.5)

        # Render valid KDE .colors file preserving [Colors:Header][Inactive]
        template = Path("/usr/share/color-schemes/BreezeDark.colors")
        pal_dark = generate_palette(feats, is_dark=True, tint_strength="subtle")
        rendered = render_kde_colors(template, pal_dark, "AuraDynamicA", "Aura Dynamic (Dark A)")
        self.assertIn("[Colors:Header][Inactive]", rendered)
        self.assertIn("ColorScheme=AuraDynamicA", rendered)
        self.assertIn("Name=Aura Dynamic (Dark A)", rendered)

        # Parse back to confirm clean INI structure
        tmp_path = Path("/tmp/test_aura_scheme.colors")
        tmp_path.write_text(rendered, encoding="utf-8")
        try:
            reparsed = parse_kde_colors_file(tmp_path)
            self.assertIn("[Colors:Header][Inactive]", reparsed)
            self.assertEqual(reparsed["[General]"]["ColorScheme"], "AuraDynamicA")
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_oklch_palette_interpolation_and_stepped_transition(self) -> None:
        self.assertAlmostEqual(ease_in_out_sine(0.0), 0.0, places=6)
        self.assertAlmostEqual(ease_in_out_sine(0.5), 0.5, places=6)
        self.assertAlmostEqual(ease_in_out_sine(1.0), 1.0, places=6)

        # Chromatic midpoint stays vivid (unlike linear RGB washout)
        mid_accent = interpolate_rgb255_oklch((40, 120, 230), (235, 145, 40), 0.5)
        _, mid_c, _ = rgb255_to_oklch(mid_accent)
        self.assertGreaterEqual(mid_c, 0.08)

        # Near-achromatic neutrals stay neutral cleanly
        mid_neutral = interpolate_rgb255_oklch((30, 32, 35), (36, 33, 31), 0.5)
        _, neu_c, _ = rgb255_to_oklch(mid_neutral)
        self.assertLess(neu_c, 0.02)

        blue_img = self._make_gradient_image(15, 45, 160, 40, 130, 240)
        amber_img = self._make_gradient_image(180, 90, 20, 245, 170, 50)
        pal_blue_dark = generate_palette(analyze_image(blue_img), is_dark=True, tint_strength="balanced")
        pal_amber_dark = generate_palette(analyze_image(amber_img), is_dark=True, tint_strength="balanced")
        pal_amber_light = generate_palette(analyze_image(amber_img), is_dark=False, tint_strength="balanced")

        self.assertIs(interpolate_palette(pal_blue_dark, pal_amber_dark, 0.0), pal_blue_dark)
        self.assertIs(interpolate_palette(pal_blue_dark, pal_amber_dark, 1.0), pal_amber_dark)
        self.assertIs(interpolate_palette(pal_blue_dark, pal_amber_light, 0.5), pal_amber_light)

        mid_pal = interpolate_palette(pal_blue_dark, pal_amber_dark, 0.5)
        self.assertNotEqual(mid_pal.accent_bg, pal_blue_dark.accent_bg)
        self.assertNotEqual(mid_pal.accent_bg, pal_amber_dark.accent_bg)
        self.assertGreater(palette_distance(pal_blue_dark, pal_amber_dark), 20.0)

        self.assertEqual(compute_ambient_drift_steps(4), 1)
        self.assertEqual(compute_ambient_drift_steps(15), 6)
        self.assertEqual(compute_ambient_drift_steps(20), 7)
        self.assertEqual(compute_ambient_drift_steps(25), 8)

        # Verify ambient drift ping-pongs 7 slots, invokes on_step, and writes external files only on final step
        calls: list[tuple[str, bool, tuple[int, int, int]]] = []
        step_events: list[tuple[str, tuple[int, int, int]]] = []

        async def _fake_apply(pal, *, slot="A", sync_externals=True, **kwargs):
            next_slot = "B" if slot == "A" else "A"
            calls.append((next_slot, sync_externals, pal.accent_bg))
            return next_slot

        with patch("aura.plasma.apply_color_scheme", side_effect=_fake_apply), patch(
            "aura.plasma.asyncio.sleep", new=AsyncMock()
        ):
            final_slot = asyncio.run(
                apply_color_scheme_transition(
                    pal_blue_dark,
                    pal_amber_dark,
                    drift_seconds=20.0,
                    smooth=True,
                    slot="A",
                    on_step=lambda s, p: step_events.append((s, p.accent_bg)),
                )
            )
            self.assertEqual(len(calls), 7)
            self.assertEqual([c[0] for c in calls], ["B", "A", "B", "A", "B", "A", "B"])
            self.assertEqual([c[1] for c in calls], [False, False, False, False, False, False, True])
            self.assertEqual(calls[-1][2], pal_amber_dark.accent_bg)
            self.assertEqual(final_slot, "B")
            self.assertEqual(len(step_events), 7)
            self.assertEqual(step_events[-1], ("B", pal_amber_dark.accent_bg))

            # Cancellation stops mid-drift cleanly and keeps on_step state consistent
            calls.clear()
            step_events.clear()
            cancel_slot = asyncio.run(
                apply_color_scheme_transition(
                    pal_blue_dark,
                    pal_amber_dark,
                    drift_seconds=20.0,
                    smooth=True,
                    slot="A",
                    cancel_check=lambda: len(calls) >= 3,
                    on_step=lambda s, p: step_events.append((s, p.accent_bg)),
                )
            )
            self.assertEqual(len(calls), 3)
            self.assertTrue(all(not c[1] for c in calls))
            self.assertEqual(len(step_events), 3)
            self.assertEqual(cancel_slot, "B")
            self.assertEqual(step_events[-1][0], "B")

            # Cross-polarity dark -> light jumps in 1 crisp step
            calls.clear()
            asyncio.run(
                apply_color_scheme_transition(
                    pal_blue_dark,
                    pal_amber_light,
                    drift_seconds=20.0,
                    smooth=True,
                    slot="A",
                )
            )
            self.assertEqual(len(calls), 1)
            self.assertTrue(calls[0][1])

            # smooth=False or negligible difference uses 1 step
            calls.clear()
            asyncio.run(
                apply_color_scheme_transition(
                    pal_blue_dark,
                    pal_amber_dark,
                    drift_seconds=20.0,
                    smooth=False,
                    slot="A",
                )
            )
            self.assertEqual(len(calls), 1)
            self.assertTrue(calls[0][1])

            calls.clear()
            asyncio.run(
                apply_color_scheme_transition(
                    pal_blue_dark,
                    pal_blue_dark,
                    drift_seconds=20.0,
                    smooth=True,
                    slot="A",
                )
            )
            self.assertEqual(len(calls), 1)
            self.assertTrue(calls[0][1])


if __name__ == "__main__":
    unittest.main()
