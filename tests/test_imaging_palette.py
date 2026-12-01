"""Unit tests for dHash perceptual hashing, OKLCH math, subtle tinting, and KDE .colors output."""

from __future__ import annotations

import unittest
from pathlib import Path

import numpy as np
from PIL import Image

from aura.db import hamming_distance64
from aura.imaging import analyze_image, compute_dhash64
from aura.palette import (
    contrast_ratio,
    generate_palette,
    oklch_to_rgb255,
    parse_kde_colors_file,
    render_kde_colors,
    rgb255_to_oklch,
)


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


if __name__ == "__main__":
    unittest.main()
