"""Multimodal contact-sheet generation and candidate vision vetting."""

from __future__ import annotations

import asyncio
import io
import json
import logging
from pathlib import Path
from typing import Any

import aiohttp
from PIL import Image, ImageDraw, ImageFont, ImageOps

from aura.llm import LLMClient

LOG = logging.getLogger(__name__)


def _load_badge_font(size: int = 18) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _build_contact_sheet_sync(
    image_paths: list[Path],
    cell_w: int = 384,
    cell_h: int = 240,
) -> bytes:
    """Render up to 4 images into a labeled 2x2 JPEG contact sheet."""
    count = max(1, min(4, len(image_paths)))
    cols = 2
    rows = 2 if count > 2 else 1
    if count == 1:
        cols, rows = 1, 1

    canvas = Image.new("RGB", (cols * cell_w, rows * cell_h), (18, 20, 26))
    draw = ImageDraw.Draw(canvas)
    font = _load_badge_font(18)

    for idx, img_path in enumerate(image_paths[:4]):
        row, col = divmod(idx, cols)
        x0 = col * cell_w
        y0 = row * cell_h
        try:
            with Image.open(img_path) as opened:
                transposed = ImageOps.exif_transpose(opened).convert("RGB")
                tile = ImageOps.fit(
                    transposed,
                    (cell_w, cell_h),
                    method=Image.Resampling.LANCZOS,
                )
            canvas.paste(tile, (x0, y0))
        except Exception as exc:
            LOG.debug("Contact sheet tile failed for %s: %s", img_path, exc)
            draw.rectangle((x0 + 2, y0 + 2, x0 + cell_w - 2, y0 + cell_h - 2), fill=(36, 38, 46))
            draw.text((x0 + 16, y0 + cell_h // 2 - 8), "(unreadable)", fill=(180, 185, 195), font=font)

        badge_box = (x0 + 8, y0 + 8, x0 + 50, y0 + 38)
        draw.rectangle(badge_box, fill=(14, 16, 22), outline=(120, 195, 255), width=2)
        draw.text((x0 + 17, y0 + 13), f"#{idx + 1}", fill=(255, 255, 255), font=font)

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=84)
    return buf.getvalue()


def build_contact_sheet(
    image_paths: list[Path],
    *,
    cell_w: int = 384,
    cell_h: int = 240,
) -> bytes:
    """Build a 2x2 numbered JPEG contact sheet (`768x480` by default) from up to 4 paths."""
    if not image_paths:
        raise ValueError("image_paths must not be empty")
    return _build_contact_sheet_sync(image_paths, cell_w=cell_w, cell_h=cell_h)


def encode_single_thumbnail(
    image_path: Path, *, max_dim: int = 512, quality: int = 82
) -> bytes | None:
    """Encode a single wallpaper file as an RGB JPEG for vision or curator inspection."""
    try:
        if not image_path.exists():
            return None
        with Image.open(image_path) as opened:
            img = ImageOps.exif_transpose(opened).convert("RGB")
            img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality)
            return buf.getvalue()
    except Exception as exc:
        LOG.debug("Thumbnail encode failed for %s: %s", image_path, exc)
        return None


def _lighting_rule(solar_phase: str, is_dark: bool) -> str:
    if solar_phase in ("dawn", "dusk"):
        return (
            "TIME-OF-DAY PREFERENCE (SUNRISE/SUNSET): Strongly prefer sunrise, sunset, golden hour, "
            "alpenglow, or twilight scenes (fit 0.8-1.0). Do NOT reject clean, atmospheric scenes "
            "that fit adjacent lighting (soft morning/day or moody evening/night) if true sunrise/sunset "
            "shots are scarce — simply score them moderately (fit 0.45-0.65) so the theme never runs out of variety. "
        )
    if solar_phase == "night" or is_dark:
        return (
            "CRITICAL TIME-OF-DAY RULE: It is NIGHT / DARK MODE. You MUST set reject=true "
            "for bright sunny daytime scenes, bright blue skies, or sunlit bright snowfields! "
            "Only accept genuine nighttime, moonlit, starry, floodlit night, or dark twilight/blue-hour scenes. "
        )
    if solar_phase == "day":
        return (
            "CRITICAL TIME-OF-DAY RULE: It is DAYTIME / LIGHT MODE. You MUST set reject=true "
            "for dark nighttime, pitch-black, starry night, or midnight scenes! "
            "Only accept genuine well-lit daytime, morning, or bright sunlit scenes. "
        )
    return ""


def _parse_verdict(entry: dict[str, Any]) -> tuple[float, bool, str]:
    try:
        fit = float(entry.get("fit") if entry.get("fit") is not None else 0.5)
    except (TypeError, ValueError):
        fit = 0.5
    fit = max(0.0, min(1.0, fit))
    reject = bool(entry.get("reject", False))
    reason = str(entry.get("reason") or "").strip()[:120]
    return (fit, reject, reason)


async def _vet_single_ai_candidate(
    llm: LLMClient,
    session: aiohttp.ClientSession,
    item: dict[str, Any],
    path: Path,
    *,
    theme_prompt: str,
    aesthetic_rubric: list[str],
    avoid_subjects: list[str],
    solar_phase: str,
    is_dark: bool,
) -> tuple[float, bool, str] | None:
    """Inspect one AI-generated wallpaper at 1024px for photorealism and physical coherence."""
    try:
        img_bytes = await asyncio.to_thread(
            encode_single_thumbnail, path, max_dim=1024, quality=88
        )
    except Exception as exc:
        LOG.debug("AI thumbnail encode failed for %s: %s", path, exc)
        return None
    if not img_bytes:
        return None

    lighting_rule = _lighting_rule(solar_phase, is_dark)
    system_prompt = (
        "You are a strict desktop wallpaper quality curator closely inspecting a single AI-generated "
        "image at high resolution. "
        + lighting_rule
        + "Examine mechanical, structural, and physical coherence carefully: reject (reject=true) any "
        "image with impossible engineering or broken details — e.g. trains/trams not sitting on "
        "continuous rails or cable trams without cables, boat/ship hulls used on land or buildings, "
        "floating/unmoored fixtures or bridge decks, warped geometry, CGI/video-game/toy-like plastic "
        "look instead of real photography, text/watermarks, or glaring artifacts. "
        "Check alignment with theme_prompt, aesthetic_rubric, and avoid_subjects without inventing "
        "unrequested mandatory objects. "
        'Return strict JSON only: {"fit": 0.0, "reject": false, "reason": "short phrase"}.'
    )
    user_payload = {
        "theme_prompt": theme_prompt,
        "title": str(item.get("title") or "")[:80],
        "solar_phase": solar_phase,
        "prefer_dark": bool(is_dark),
        "aesthetic_rubric": [str(x) for x in aesthetic_rubric[:8]],
        "avoid_subjects": [str(x) for x in avoid_subjects[:10]],
    }
    parsed, _provider = await llm.chat_json(
        session,
        system_prompt=system_prompt,
        messages=[{"role": "user", "content": json.dumps(user_payload, ensure_ascii=True)}],
        image_jpeg_bytes=img_bytes,
        temperature=0.15,
        timeout_s=28.0,
        thinking="low",
    )
    if not isinstance(parsed, dict):
        return None
    return _parse_verdict(parsed)


async def vet_candidates_batch(
    llm: LLMClient,
    session: aiohttp.ClientSession,
    batch: list[dict[str, Any]],
    *,
    theme_prompt: str,
    aesthetic_rubric: list[str],
    avoid_subjects: list[str],
    solar_phase: str,
    is_dark: bool,
) -> dict[int, tuple[float, bool, str]]:
    """Visually vet up to 4 candidate wallpapers via a 2x2 contact sheet.

    Returns `{candidate_id: (fit_0_to_1, reject_bool, short_reason)}`.
    """
    if not batch:
        return {}
    status = llm.status()
    if not status.get("vision_enabled"):
        return {}

    valid_items: list[tuple[dict[str, Any], Path]] = []
    for item in batch[:4]:
        raw_path = item.get("local_path") or item.get("thumb_path") or item.get("file_path")
        if not raw_path:
            continue
        p = Path(str(raw_path))
        if p.exists():
            valid_items.append((item, p))

    if not valid_items:
        return {}

    ai_items = [(item, p) for item, p in valid_items if str(item.get("source") or "") == "ai_gen"]
    photo_items = [(item, p) for item, p in valid_items if str(item.get("source") or "") != "ai_gen"]
    results: dict[int, tuple[float, bool, str]] = {}

    for item, path in ai_items:
        verdict = await _vet_single_ai_candidate(
            llm,
            session,
            item,
            path,
            theme_prompt=theme_prompt,
            aesthetic_rubric=aesthetic_rubric,
            avoid_subjects=avoid_subjects,
            solar_phase=solar_phase,
            is_dark=is_dark,
        )
        if verdict is not None:
            results[int(item["id"])] = verdict

    if not photo_items:
        return results

    paths = [pair[1] for pair in photo_items]
    try:
        sheet_bytes = await asyncio.to_thread(build_contact_sheet, paths)
    except Exception as exc:
        LOG.debug("Contact sheet creation failed: %s", exc)
        return results

    slot_meta = []
    for idx, (item, _) in enumerate(photo_items, start=1):
        slot_meta.append(
            {
                "slot": idx,
                "source": str(item.get("source") or ""),
                "title": str(item.get("title") or "")[:60],
            }
        )

    lighting_rule = _lighting_rule(solar_phase, is_dark)

    system_prompt = (
        "You are a desktop wallpaper quality curator inspecting a numbered 2x2 contact sheet "
        "(#1 top-left, #2 top-right, #3 bottom-left, #4 bottom-right). "
        "IMPORTANT: Ignore the small dark/cyan #1, #2, #3, #4 badges in the top-left corner of each tile — "
        "those are contact-sheet slot numbers added by the harness, NOT text overlays inside the photograph. "
        + lighting_rule
        + "Score each slot honestly for use as a clean desktop wallpaper matching the theme. "
        "Reject images with road signs, heavy text overlays, watermarks, infographics/diagrams, "
        "unrelated buildings/portraits, low-res artifacts, or awkward collages. "
        'Return strict JSON only: {"items": [{"slot": 1, "fit": 0.0, "reject": false, "reason": "short phrase"}]}.'
    )
    user_payload = {
        "theme_prompt": theme_prompt,
        "solar_phase": solar_phase,
        "prefer_dark": bool(is_dark),
        "aesthetic_rubric": [str(x) for x in aesthetic_rubric[:8]],
        "avoid_subjects": [str(x) for x in avoid_subjects[:10]],
        "slots": slot_meta,
    }

    parsed, _provider = await llm.chat_json(
        session,
        system_prompt=system_prompt,
        messages=[{"role": "user", "content": json.dumps(user_payload, ensure_ascii=True)}],
        image_jpeg_bytes=sheet_bytes,
        temperature=0.15,
        timeout_s=22.0,
    )
    if not parsed:
        return results

    items_raw = parsed.get("items")
    if not isinstance(items_raw, list):
        return results

    for entry in items_raw:
        if not isinstance(entry, dict):
            continue
        try:
            slot = int(entry.get("slot") or 0)
        except (TypeError, ValueError):
            continue
        if not (1 <= slot <= len(photo_items)):
            continue
        cand_id = int(photo_items[slot - 1][0]["id"])
        results[cand_id] = _parse_verdict(entry)

    return results
