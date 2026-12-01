"""Perceptual image analysis (dHash, luminance, busyness, OKLab/OKLCH extraction)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import numpy as np
from PIL import Image


@dataclass(frozen=True)
class ImageFeatures:
    """Extracted perceptual and color features for a wallpaper image."""

    width: int
    height: int
    phash: int
    mean_luma: float
    p90_luma: float
    saturation: float
    busyness: float
    dominant_hue_deg: float
    accent_hue_deg: float
    accent_chroma: float
    swatches_hex: list[str]


def srgb_to_linear_np(arr: np.ndarray) -> np.ndarray:
    """Convert normalized sRGB array [0, 1] to linear RGB."""
    return np.where(
        arr <= 0.04045,
        arr / 12.92,
        np.power(np.clip((arr + 0.055) / 1.055, 0.0, None), 2.4),
    )


def linear_to_srgb_np(arr: np.ndarray) -> np.ndarray:
    """Convert linear RGB array [0, 1] to sRGB [0, 1]."""
    clipped = np.clip(arr, 0.0, 1.0)
    return np.where(
        clipped <= 0.0031308,
        clipped * 12.92,
        1.055 * np.power(clipped, 1.0 / 2.4) - 0.055,
    )


def linear_rgb_to_oklab_np(rgb: np.ndarray) -> np.ndarray:
    """Convert (..., 3) linear RGB array to OKLab (L, a, b)."""
    r = rgb[..., 0]
    g = rgb[..., 1]
    b = rgb[..., 2]

    l = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b

    l_ = np.cbrt(np.maximum(l, 0.0))
    m_ = np.cbrt(np.maximum(m, 0.0))
    s_ = np.cbrt(np.maximum(s, 0.0))

    L = 0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_
    A = 1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_
    B = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_
    return np.stack([L, A, B], axis=-1)


def oklab_to_linear_rgb_np(lab: np.ndarray) -> np.ndarray:
    """Convert (..., 3) OKLab array to linear RGB."""
    L = lab[..., 0]
    A = lab[..., 1]
    B = lab[..., 2]

    l_ = L + 0.3963377774 * A + 0.2158037573 * B
    m_ = L - 0.1055613458 * A - 0.0638541728 * B
    s_ = L - 0.0894841775 * A - 1.2914855480 * B

    l = l_ * l_ * l_
    m = m_ * m_ * m_
    s = s_ * s_ * s_

    r = +4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s
    g = -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s
    b = -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s
    return np.stack([r, g, b], axis=-1)


def compute_dhash64(img: Image.Image) -> int:
    """Compute unsigned 64-bit difference hash (9x8 grayscale horizontal gradients)."""
    small = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.int16)
    diff = arr[:, 1:] > arr[:, :-1]
    bits = diff.reshape(-1)
    h = 0
    for idx, bit in enumerate(bits):
        if bit:
            h |= 1 << idx
    return int(h)


def _kmeans_oklab(
    pixels_lab: np.ndarray, k: int = 6, iters: int = 12, seed: int = 42
) -> tuple[np.ndarray, np.ndarray]:
    """Deterministic lightweight k-means clustering in OKLab space."""
    n = pixels_lab.shape[0]
    if n == 0:
        return np.zeros((1, 3), dtype=np.float64), np.array([1.0])
    if n <= k:
        weights = np.full(n, 1.0 / n)
        return pixels_lab.copy(), weights

    rng = np.random.default_rng(seed)
    # K-means++ deterministic seeded init on subsampled points
    sample = pixels_lab
    if n > 4000:
        idx = rng.choice(n, size=4000, replace=False)
        sample = pixels_lab[idx]

    centers = np.empty((k, 3), dtype=np.float64)
    first = int(rng.integers(0, sample.shape[0]))
    centers[0] = sample[first]
    dist_sq = np.sum((sample - centers[0]) ** 2, axis=1)
    for c_idx in range(1, k):
        total = float(np.sum(dist_sq))
        if total <= 1e-12:
            centers[c_idx] = sample[c_idx % sample.shape[0]]
            continue
        probs = dist_sq / total
        chosen = int(rng.choice(sample.shape[0], p=probs))
        centers[c_idx] = sample[chosen]
        new_d = np.sum((sample - centers[c_idx]) ** 2, axis=1)
        dist_sq = np.minimum(dist_sq, new_d)

    labels = np.zeros(sample.shape[0], dtype=np.int32)
    for _ in range(iters):
        dists = np.sum((sample[:, None, :] - centers[None, :, :]) ** 2, axis=2)
        new_labels = np.argmin(dists, axis=1)
        if np.array_equal(new_labels, labels):
            break
        labels = new_labels
        for j in range(k):
            mask = labels == j
            if np.any(mask):
                centers[j] = np.mean(sample[mask], axis=0)

    counts = np.bincount(labels, minlength=k).astype(np.float64)
    weights = counts / max(1.0, float(np.sum(counts)))
    return centers, weights


def _oklab_to_hex(L: float, a: float, b: float) -> str:
    lin = oklab_to_linear_rgb_np(np.array([L, a, b], dtype=np.float64))
    srgb = linear_to_srgb_np(lin)
    r, g, b_ch = [int(round(float(x) * 255.0)) for x in np.clip(srgb, 0.0, 1.0)]
    return f"#{r:02x}{g:02x}{b_ch:02x}"


def analyze_image(source: Path | str | Image.Image) -> ImageFeatures:
    """Analyze an image file or PIL Image for luminance, busyness, dHash, and OKLCH palette."""
    if isinstance(source, Image.Image):
        orig_w, orig_h = source.size
        img_rgb = source.convert("RGB")
        phash = compute_dhash64(source)
    else:
        with Image.open(source) as opened:
            orig_w, orig_h = opened.size
            img_rgb = opened.convert("RGB")
            phash = compute_dhash64(opened)

    thumb = img_rgb.resize((160, 100), Image.Resampling.BILINEAR)
    srgb = np.asarray(thumb, dtype=np.float64) / 255.0
    lin = srgb_to_linear_np(srgb)

    # Rec. 709 perceived relative luminance
    luma = 0.2126 * lin[..., 0] + 0.7152 * lin[..., 1] + 0.0722 * lin[..., 2]
    mean_luma = float(np.mean(luma))
    p90_luma = float(np.percentile(luma, 90))

    # Gradient energy busyness (0..1)
    gx = np.abs(luma[:, 1:] - luma[:, :-1])
    gy = np.abs(luma[1:, :] - luma[:-1, :])
    grad_mean = 0.5 * (float(np.mean(gx)) + float(np.mean(gy)))
    busyness = float(np.clip(grad_mean * 6.0, 0.0, 1.0))

    lab = linear_rgb_to_oklab_np(lin)
    chroma_map = np.hypot(lab[..., 1], lab[..., 2])
    saturation = float(np.clip(np.mean(chroma_map) / 0.18, 0.0, 1.0))

    flat_lab = lab.reshape(-1, 3)
    centers, weights = _kmeans_oklab(flat_lab, k=6, iters=12, seed=42)

    # Dominant hue: largest cluster with chroma > 0.025 (else largest cluster / neutral 210 deg)
    best_dom_score = -1.0
    dominant_hue = 210.0
    best_accent_score = -1.0
    accent_hue = 210.0
    accent_chroma = 0.11

    cluster_items: list[tuple[float, float, float, float, float]] = []
    for idx in range(centers.shape[0]):
        w = float(weights[idx])
        if w <= 0.0:
            continue
        L, a, b = float(centers[idx, 0]), float(centers[idx, 1]), float(centers[idx, 2])
        c = math.hypot(a, b)
        h = (math.degrees(math.atan2(b, a)) + 360.0) % 360.0
        cluster_items.append((w, L, a, b, c))

        if c >= 0.025 and w > best_dom_score:
            best_dom_score = w
            dominant_hue = h

        # Accent favors chromatic, mid-lightness, non-tiny clusters
        light_penalty = 1.0 if (0.28 <= L <= 0.82) else 0.45
        salience = (w ** 0.5) * min(c, 0.24) * light_penalty
        if c >= 0.03 and salience > best_accent_score:
            best_accent_score = salience
            accent_hue = h
            accent_chroma = max(0.08, min(0.16, c))

    if best_dom_score < 0:
        dominant_hue = 210.0
    if best_accent_score < 0:
        accent_hue = dominant_hue
        accent_chroma = 0.08

    # Sort swatches by weight descending (top 5)
    cluster_items.sort(key=lambda item: item[0], reverse=True)
    swatches = [_oklab_to_hex(item[1], item[2], item[3]) for item in cluster_items[:5]]
    while len(swatches) < 5 and swatches:
        swatches.append(swatches[-1])

    return ImageFeatures(
        width=int(orig_w),
        height=int(orig_h),
        phash=phash,
        mean_luma=mean_luma,
        p90_luma=p90_luma,
        saturation=saturation,
        busyness=busyness,
        dominant_hue_deg=float(dominant_hue),
        accent_hue_deg=float(accent_hue),
        accent_chroma=float(accent_chroma),
        swatches_hex=swatches,
    )


def features_from_dict(
    data: dict[str, object], width: int = 0, height: int = 0, phash: int = 0
) -> ImageFeatures:
    """Reconstruct ImageFeatures from stored DB metadata dictionary."""
    swatches = data.get("swatches_hex")
    if not isinstance(swatches, list):
        swatches = []
    return ImageFeatures(
        width=width,
        height=height,
        phash=phash,
        mean_luma=float(data.get("mean_luma", 0.5) or 0.5),
        p90_luma=float(data.get("p90_luma", 0.7) or 0.7),
        saturation=float(data.get("saturation", 0.3) or 0.3),
        busyness=float(data.get("busyness", 0.3) or 0.3),
        dominant_hue_deg=float(data.get("dominant_hue_deg", 210.0) or 210.0),
        accent_hue_deg=float(data.get("accent_hue_deg", 210.0) or 210.0),
        accent_chroma=float(data.get("accent_chroma", 0.11) or 0.11),
        swatches_hex=[str(s) for s in swatches[:5]],
    )
