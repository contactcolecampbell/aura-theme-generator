"""Async AI wallpaper generation via Gemini native image models with OpenAI fallback."""

from __future__ import annotations

import base64
import io
import logging
import random
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
from PIL import Image

LOG = logging.getLogger(__name__)

DEFAULT_GEMINI_IMAGE_MODELS = (
    "gemini-3.1-flash-image",
    "gemini-3.1-flash-image-preview",
    "gemini-2.5-flash-image",
)

_VARIATION_HINTS = (
    "panoramic vista",
    "dramatic atmospheric perspective",
    "serene wide-angle landscape",
    "crisp editorial telephoto compression",
    "rich foreground-to-horizon depth",
)


@dataclass(frozen=True)
class GeneratedImage:
    """Metadata and local file path for a generated AI wallpaper."""

    path: Path
    provider: str
    model: str
    external_id: str
    width: int
    height: int


@dataclass(frozen=True)
class GenerationResult:
    """Detailed outcome from an AI wallpaper generation attempt."""

    image: GeneratedImage | None
    error: str = ""
    quota_exceeded: bool = False


def choose_aspect_ratio(display_w: int, display_h: int) -> str:
    """Select the closest supported Gemini image aspect ratio for the active display."""
    ar = display_w / max(1, display_h)
    if ar >= 2.0:
        return "21:9"
    if ar >= 1.66:
        return "16:9"
    if ar >= 1.42:
        return "3:2"
    if ar >= 1.2:
        return "4:3"
    return "16:9"


def _phase_lighting_cue(solar_phase: str, is_dark: bool) -> str:
    phase = (solar_phase or "day").lower()
    if phase == "dawn":
        if is_dark:
            return (
                "early pre-dawn sunrise twilight, subdued deep indigo sky with a soft "
                "pastel rose-gold horizon, gentle morning mist, muted lower exposure"
            )
        return (
            "early sunrise twilight, pastel rose, warm gold, and indigo horizon, "
            "gentle morning mist, balanced moderate morning brightness"
        )
    if phase == "day":
        return (
            "crisp bright natural daylight, clear sunlit atmosphere, vibrant natural "
            "colors, open sunlit exposure"
        )
    if phase == "dusk":
        return (
            "late sunset dusk and blue-hour twilight, deep indigo-violet sky with warm "
            "low amber-crimson horizon glow, darker atmospheric exposure"
        )
    return (
        "true nighttime scene, deep midnight blue and near-black sky, crisp moonlight "
        "or starlight with subtle distant warm glow, low-key dark photographic exposure "
        "suitable for a dark desktop theme"
    )


def _clean_terms(raw: Any, limit: int) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        s = " ".join(str(item or "").split()).strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
            if len(out) >= limit:
                break
    return out


def build_wallpaper_prompt(
    theme_prompt: str,
    *,
    solar_phase: str,
    is_dark: bool,
    taste_profile: dict[str, Any] | None = None,
    variation_hint: str = "",
    rng: random.Random | None = None,
) -> tuple[str, str]:
    """Build a detailed landscape wallpaper prompt and concise display title."""
    clean_theme = " ".join(str(theme_prompt or "scenic landscape").split()).strip()
    phase = (solar_phase or "day").lower()
    if phase not in ("dawn", "day", "dusk", "night"):
        phase = "night" if is_dark else "day"

    rand = rng or random.Random()
    comp_hint = variation_hint.strip() or rand.choice(_VARIATION_HINTS)
    lighting = _phase_lighting_cue(phase, is_dark)

    taste = taste_profile or {}
    subject_boosts = _clean_terms(
        taste.get("subject_boosts") or taste.get("boost_tags"), 4
    )
    aesthetic_rubric = _clean_terms(taste.get("aesthetic_rubric"), 4)
    steering_notes = _clean_terms(taste.get("steering_notes"), 2)
    avoid_subjects = _clean_terms(
        taste.get("avoid_subjects") or taste.get("avoid_tags"), 6
    )

    parts = [
        f"Subject: {clean_theme}.",
        f"Composition: {comp_hint}.",
        f"Lighting & mood: {lighting}.",
    ]
    if subject_boosts:
        parts.append(f"Emphasize subjects/elements: {', '.join(subject_boosts)}.")
    if aesthetic_rubric:
        parts.append(f"Style & aesthetic: {', '.join(aesthetic_rubric)}.")
    if steering_notes:
        parts.append(f"User direction: {'; '.join(steering_notes)}.")
    if avoid_subjects:
        parts.append(f"Avoid: {', '.join(avoid_subjects)}.")
    parts.append(
        "Full-bleed widescreen desktop wallpaper photograph, ultra-detailed, natural lighting, "
        "clean breathing room for desktop icons. Strictly NO text, NO typography, NO logos, "
        "NO watermarks, NO borders or frames, NO split panels, NO UI overlays."
    )

    prompt_text = " ".join(parts)
    phase_label = phase.capitalize()
    suffix = f" ({phase_label})"
    prefix = "AI: "
    max_theme_len = max(8, 60 - len(prefix) - len(suffix))
    short_theme = clean_theme
    if len(short_theme) > max_theme_len:
        short_theme = short_theme[: max_theme_len - 1].rstrip() + "…"
    display_title = f"{prefix}{short_theme}{suffix}"[:60]
    return prompt_text, display_title


def _decode_and_save_image(raw_bytes: bytes, dest_path: Path) -> tuple[int, int] | None:
    """Validate minimum dimensions and atomically save decoded image bytes as JPEG."""
    tmp_path = dest_path.with_suffix(".jpg.tmp")
    try:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(io.BytesIO(raw_bytes)) as img:
            w, h = img.size
            if w < 1024 or h < 600:
                LOG.debug("AI image rejected for small size: %dx%d", w, h)
                return None
            rgb = img if img.mode == "RGB" else img.convert("RGB")
            rgb.save(tmp_path, format="JPEG", quality=93, optimize=True)
        tmp_path.replace(dest_path)
        return int(w), int(h)
    except Exception as exc:
        LOG.debug("Failed decoding/saving AI wallpaper: %s", exc)
        tmp_path.unlink(missing_ok=True)
        return None


def _extract_gemini_image_bytes(data: dict[str, Any]) -> bytes | None:
    for cand in data.get("candidates") or []:
        content = cand.get("content") or {}
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict) and inline.get("data"):
                try:
                    return base64.b64decode(str(inline["data"]))
                except Exception:
                    continue
    return None


def _gemini_gen_configs(aspect_ratio: str) -> list[dict[str, Any]]:
    fallback_ar = "16:9" if aspect_ratio == "3:2" else aspect_ratio
    return [
        {
            "responseModalities": ["IMAGE"],
            "imageConfig": {"aspectRatio": aspect_ratio, "imageSize": "2K"},
        },
        {
            "responseModalities": ["IMAGE"],
            "imageConfig": {"aspectRatio": fallback_ar},
        },
        {
            "responseModalities": ["TEXT", "IMAGE"],
        },
    ]


async def _generate_via_gemini(
    session: aiohttp.ClientSession,
    *,
    api_key: str,
    model: str,
    prompt: str,
    cache_dir: Path,
    aspect_ratio: str,
    timeout_s: float,
) -> GenerationResult:
    models = [
        m.strip()
        for m in dict.fromkeys([model, *DEFAULT_GEMINI_IMAGE_MODELS])
        if m and m.strip()
    ]
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    gen_configs = _gemini_gen_configs(aspect_ratio)
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    last_error = ""
    saw_quota = False

    for cand_model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{cand_model}:generateContent"
        for attempt_idx, gen_cfg in enumerate(gen_configs):
            payload = {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": gen_cfg,
            }
            try:
                async with session.post(
                    url, headers=headers, json=payload, timeout=timeout
                ) as resp:
                    if resp.status == 400:
                        err_body = (await resp.text())[:300]
                        LOG.debug(
                            "Gemini image %s returned 400 on attempt %d: %s",
                            cand_model,
                            attempt_idx + 1,
                            err_body,
                        )
                        last_error = f"Gemini image {cand_model} rejected request parameters (HTTP 400)."
                        if attempt_idx + 1 < len(gen_configs):
                            continue
                        break
                    if resp.status == 404:
                        LOG.info(
                            "Gemini image model %s returned 404; trying fallback",
                            cand_model,
                        )
                        last_error = f"Gemini image model {cand_model} unavailable (HTTP 404)."
                        break
                    if resp.status == 429:
                        err_body = (await resp.text())[:300]
                        LOG.warning(
                            "Gemini image %s failed HTTP 429: %s",
                            cand_model,
                            err_body,
                        )
                        saw_quota = True
                        last_error = (
                            "Gemini image generation quota exceeded (HTTP 429) — "
                            "Google AI Studio free tier requires billing for image models, "
                            "or add an OpenAI key in Settings."
                        )
                        break
                    if resp.status in (401, 403):
                        err_body = (await resp.text())[:300]
                        LOG.warning(
                            "Gemini image %s failed HTTP %d: %s",
                            cand_model,
                            resp.status,
                            err_body,
                        )
                        last_error = f"Gemini image API rejected request (HTTP {resp.status})."
                        break
                    if resp.status >= 400:
                        err_body = (await resp.text())[:300]
                        LOG.warning(
                            "Gemini image %s failed HTTP %d: %s",
                            cand_model,
                            resp.status,
                            err_body,
                        )
                        last_error = f"Gemini image API error (HTTP {resp.status})."
                        break
                    data = await resp.json()
            except Exception as exc:
                LOG.warning("Gemini image request error (%s): %s", cand_model, exc)
                last_error = f"Gemini image request failed: {exc}"
                break

            raw_bytes = _extract_gemini_image_bytes(data)
            if not raw_bytes:
                LOG.warning("Gemini image %s returned HTTP 200 without image bytes", cand_model)
                last_error = f"Gemini image {cand_model} returned no image bytes."
                break

            uid = uuid.uuid4().hex[:12]
            dest_path = cache_dir / f"ai_gen_{uid}.jpg"
            dims = _decode_and_save_image(raw_bytes, dest_path)
            if dims is None:
                last_error = f"Gemini image {cand_model} output failed size/image validation."
                break
            w, h = dims
            LOG.info(
                "Generated AI wallpaper via Gemini %s (%dx%d -> %s)",
                cand_model,
                w,
                h,
                dest_path.name,
            )
            return GenerationResult(
                image=GeneratedImage(
                    path=dest_path,
                    provider="gemini",
                    model=cand_model,
                    external_id=uid,
                    width=w,
                    height=h,
                )
            )

    return GenerationResult(image=None, error=last_error, quota_exceeded=saw_quota)


async def _generate_via_openai(
    session: aiohttp.ClientSession,
    *,
    api_key: str,
    base_url: str,
    prompt: str,
    cache_dir: Path,
    timeout_s: float,
) -> GenerationResult:
    url = f"{base_url.rstrip('/')}/images/generations"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    payload = {
        "model": "gpt-image-1",
        "prompt": prompt,
        "size": "1536x1024",
        "n": 1,
    }
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    try:
        async with session.post(url, headers=headers, json=payload, timeout=timeout) as resp:
            if resp.status in (402, 429):
                err_body = (await resp.text())[:300]
                LOG.warning("OpenAI image generation failed HTTP %d: %s", resp.status, err_body)
                return GenerationResult(
                    image=None,
                    error=f"OpenAI image generation quota/billing error (HTTP {resp.status}).",
                    quota_exceeded=True,
                )
            if resp.status >= 400:
                err_body = (await resp.text())[:300]
                LOG.warning("OpenAI image generation failed HTTP %d: %s", resp.status, err_body)
                return GenerationResult(
                    image=None,
                    error=f"OpenAI image API error (HTTP {resp.status}).",
                )
            data = await resp.json()
    except Exception as exc:
        LOG.warning("OpenAI image generation error: %s", exc)
        return GenerationResult(image=None, error=f"OpenAI image request failed: {exc}")

    items = data.get("data") or []
    if not items or not isinstance(items[0], dict):
        return GenerationResult(image=None, error="OpenAI image API returned an empty result.")

    raw_bytes: bytes | None = None
    b64_val = items[0].get("b64_json")
    if b64_val:
        try:
            raw_bytes = base64.b64decode(str(b64_val))
        except Exception:
            return GenerationResult(image=None, error="Failed decoding OpenAI base64 image.")
    elif items[0].get("url"):
        try:
            async with session.get(str(items[0]["url"]), timeout=timeout) as img_resp:
                if img_resp.status == 200:
                    raw_bytes = await img_resp.read()
        except Exception as exc:
            LOG.warning("Failed downloading OpenAI generated image URL: %s", exc)
            return GenerationResult(
                image=None, error=f"Failed downloading OpenAI generated image: {exc}"
            )

    if not raw_bytes:
        return GenerationResult(image=None, error="OpenAI image API returned no image data.")

    uid = uuid.uuid4().hex[:12]
    dest_path = cache_dir / f"ai_gen_{uid}.jpg"
    dims = _decode_and_save_image(raw_bytes, dest_path)
    if dims is None:
        return GenerationResult(
            image=None, error="OpenAI generated image failed size/image validation."
        )
    w, h = dims
    LOG.info("Generated AI wallpaper via OpenAI gpt-image-1 (%dx%d -> %s)", w, h, dest_path.name)
    return GenerationResult(
        image=GeneratedImage(
            path=dest_path,
            provider="openai",
            model="gpt-image-1",
            external_id=uid,
            width=w,
            height=h,
        )
    )


async def generate_ai_wallpaper_detailed(
    session: aiohttp.ClientSession,
    *,
    gemini_api_key: str | None = None,
    openai_api_key: str | None = None,
    openai_base_url: str = "https://api.openai.com/v1",
    model: str = "gemini-3.1-flash-image",
    prompt: str,
    cache_dir: Path,
    display_w: int = 2560,
    display_h: int = 1600,
    timeout_s: float = 45.0,
) -> GenerationResult:
    """Generate a landscape AI wallpaper and return full image/error/quota outcome."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    aspect_ratio = choose_aspect_ratio(display_w, display_h)
    last_failure = GenerationResult(image=None)

    if gemini_api_key and gemini_api_key.strip():
        res = await _generate_via_gemini(
            session,
            api_key=gemini_api_key.strip(),
            model=model,
            prompt=prompt,
            cache_dir=cache_dir,
            aspect_ratio=aspect_ratio,
            timeout_s=timeout_s,
        )
        if res.image is not None:
            return res
        last_failure = res

    if openai_api_key and openai_api_key.strip():
        res2 = await _generate_via_openai(
            session,
            api_key=openai_api_key.strip(),
            base_url=openai_base_url,
            prompt=prompt,
            cache_dir=cache_dir,
            timeout_s=timeout_s,
        )
        if res2.image is not None:
            return res2
        return res2 if res2.error else last_failure

    return last_failure


async def generate_ai_wallpaper(
    session: aiohttp.ClientSession,
    *,
    gemini_api_key: str | None = None,
    openai_api_key: str | None = None,
    openai_base_url: str = "https://api.openai.com/v1",
    model: str = "gemini-3.1-flash-image",
    prompt: str,
    cache_dir: Path,
    display_w: int = 2560,
    display_h: int = 1600,
    timeout_s: float = 45.0,
) -> GeneratedImage | None:
    """Generate a high-res landscape AI wallpaper via Gemini (primary) or OpenAI (fallback)."""
    outcome = await generate_ai_wallpaper_detailed(
        session,
        gemini_api_key=gemini_api_key,
        openai_api_key=openai_api_key,
        openai_base_url=openai_base_url,
        model=model,
        prompt=prompt,
        cache_dir=cache_dir,
        display_w=display_w,
        display_h=display_h,
        timeout_s=timeout_s,
    )
    return outcome.image
