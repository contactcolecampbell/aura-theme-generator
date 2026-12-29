"""Async AI wallpaper generation.

Providers are tried in order until one returns an image: Gemini, OpenAI, Cloudflare Workers AI
(free daily allowance), then a local Z-Image Turbo model through stable-diffusion.cpp, which only
runs while the computer is on AC power.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import io
import json
import logging
import math
import os
import random
import shutil
import signal
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
from PIL import Image

from aura import gpu

LOG = logging.getLogger(__name__)

DEFAULT_GEMINI_IMAGE_MODELS = (
    "gemini-3.1-flash-image",
    "gemini-3.1-flash-image-preview",
    "gemini-2.5-flash-image",
)

CLOUDFLARE_API_BASE = "https://api.cloudflare.com/client/v4"
# Most photorealistic first. All share Cloudflare's free 10,000 "neurons" a day (resets 00:00 UTC):
# roughly 6 klein-9b, 40 klein-4b or 100 schnell images. schnell only makes 1024x1024 images.
CLOUDFLARE_IMAGE_MODELS = (
    "@cf/black-forest-labs/flux-2-klein-9b",
    "@cf/black-forest-labs/flux-2-klein-4b",
    "@cf/black-forest-labs/flux-1-schnell",
)


# After a quota error a provider is skipped for a while (the caller owns the cooldown dict).
_QUOTA_COOLDOWN_S = 1800.0
_LOCAL_LOCK: asyncio.Lock | None = None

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
    cancelled: bool = False


@dataclass(frozen=True)
class LocalModel:
    """A local text-to-image model run by stable-diffusion.cpp's sd-cli (files in models/)."""

    key: str
    label: str
    short: str  # "Krea 2", for "Alternate Krea 2 and ERNIE"
    weight: str  # "light" or "heavy"
    files: dict[str, str]  # role ("diffusion", "llm", "vae") -> file name
    # RAM one 1792x1120 render takes, in GiB: the largest drop in MemAvailable over 5 renders on
    # an RTX 5070 Laptop (8 GB) with --offload-to-cpu, rounded up to 0.5 (2026-12-03 bake-off).
    ram_gb: float
    steps: int = 8
    cfg_scale: float = 1.0
    timeout_s: float = 900.0  # measured renders take 42-85 s at 1792x1120, 186 s at 2560x1600
    # Largest size in megapixels the model still draws cleanly. Above it, models repeat objects
    # and oversharpen (ERNIE at 2560x1600 multiplied a chalet; Krea 2 stayed clean, 2026-12-03).
    max_mp: float = 2.0


# Local fallback models (scripts/setup-local-model.sh downloads them). Z-Image Turbo is the light
# default; the heavy models need more RAM and time and are picked in Configure → Local model.
LOCAL_MODELS: dict[str, LocalModel] = {
    "z-image-turbo": LocalModel(
        key="z-image-turbo",
        label="Z-Image Turbo",
        short="Z-Image",
        weight="light",
        files={
            "diffusion": "z_image_turbo-Q6_K.gguf",
            "llm": "Qwen3-4B-Instruct-2507-Q4_K_M.gguf",
            "vae": "z_image_turbo_vae.safetensors",
        },
        ram_gb=6.5,  # measured 6.2 GB, 42 s
    ),
    "krea2-turbo": LocalModel(
        key="krea2-turbo",
        label="Krea 2 Turbo",
        short="Krea 2",
        weight="heavy",
        files={
            "diffusion": "Krea-2-Turbo-Q6_K.gguf",
            "llm": "Qwen3VL-4B-Instruct-Q8_0.gguf",
            "vae": "wan_2.1_vae.safetensors",
        },
        ram_gb=12.5,  # measured 12.4 GB, 84 s (2560x1600: 10.6 GB RSS, 186 s)
        max_mp=4.1,  # clean at 2560x1600
    ),
    "ernie-image-turbo": LocalModel(
        key="ernie-image-turbo",
        label="ERNIE-Image Turbo",
        short="ERNIE",
        weight="heavy",
        files={
            "diffusion": "ernie-image-turbo-Q8_0.gguf",
            "llm": "Ministral-3-3B-Instruct-2512-Q8_0.gguf",
            "vae": "flux2-vae.safetensors",
        },
        ram_gb=10.5,  # measured 10.1 GB, 58 s
    ),
}
# Free RAM kept for the rest of the desktop while a render runs.
RAM_HEADROOM_GB = 2.0
# Daytime renders (1792x1120) decode in one piece; bigger ones use --vae-tiling.
VAE_TILING_ABOVE_PX = 1792 * 1120
DEFAULT_LOCAL_MODEL = "z-image-turbo"
HEAVY_LOCAL_MODELS = tuple(k for k, m in LOCAL_MODELS.items() if m.weight == "heavy")
# local_ai_model = "auto": alternate the heavier models, then favour the one whose pictures get
# saved for each kind of scene (aura.model_chooser). The daemon resolves it to a model key.
AUTO_LOCAL_MODEL = "auto"
LOCAL_MODEL_NAME = DEFAULT_LOCAL_MODEL
LOCAL_MODEL_FILES = LOCAL_MODELS[DEFAULT_LOCAL_MODEL].files
POWER_SUPPLY_DIR = Path("/sys/class/power_supply")

# "Mostly idle" for a local generation: CPU and GPU quiet, and the model fits in free RAM.
IDLE_MAX_CPU = 0.30  # busy share of all cores over a 1 s sample
IDLE_MAX_LOAD_PER_CPU = 0.35  # 1-minute load average per core
IDLE_MAX_GPU_PERCENT = 25


def is_on_ac_power(power_dir: Path = POWER_SUPPLY_DIR) -> bool:
    """True when plugged in. Machines without a mains sensor (desktops) count as plugged in."""
    try:
        supplies = list(power_dir.iterdir())
    except OSError:
        return True
    saw_mains = False
    for supply in supplies:
        try:
            if (supply / "type").read_text().strip() != "Mains":
                continue
            saw_mains = True
            if (supply / "online").read_text().strip() == "1":
                return True
        except OSError:
            continue
    return not saw_mains


def local_render_mp(model_key: str, display_w: int, display_h: int, wanted: float | None = None) -> float:
    """Megapixels for a local render: 2 MP by default, or up to `wanted`, but never more than the
    screen shows or the model draws cleanly (`LocalModel.max_mp`)."""
    if not wanted:
        return 2.0
    screen = display_w * display_h / 1_000_000
    return max(1.0, min(wanted, screen, local_model(model_key).max_mp))


def generation_size(display_w: int, display_h: int, *, megapixels: float = 2.0) -> tuple[int, int]:
    """About `megapixels` at the display's aspect ratio, in multiples of 16 (model-friendly)."""
    ar = max(0.5, min(3.0, display_w / max(1, display_h)))
    height = math.sqrt(megapixels * 1_000_000 / ar)
    width = height * ar
    return max(1024, int(round(width / 16)) * 16), max(640, int(round(height / 16)) * 16)


def local_model(key: str | None) -> LocalModel:
    return LOCAL_MODELS.get(str(key or ""), LOCAL_MODELS[DEFAULT_LOCAL_MODEL])


# Which graphics cards each kind of sd-cli build draws on.
LOCAL_BACKENDS = ("cuda", "vulkan", "rocm", "cpu")
# A note beside sd-cli saying what kind of build it is (`local-ai install` writes it).
LOCAL_BUILD_FILE = "aura-build.json"
# How much longer than the CUDA timings a render may take before Aura gives up on it. Only CUDA
# has been measured (RTX 5070 Laptop); the others are generous guesses until someone measures them.
LOCAL_TIMEOUT_SCALE = {"cuda": 1.0, "rocm": 2.0, "vulkan": 3.0, "cpu": 10.0}


@dataclass(frozen=True)
class LocalBuild:
    """The sd-cli that is installed: what it draws on, and which device it was told to use."""

    # An sd-cli with no note beside it was built by hand with CUDA, the only kind there was
    # before 2026-12-29, so that stays the meaning of "no note".
    backend: str = "cuda"
    device: str = ""  # a name from `sd-cli --list-devices`; empty lets sd-cli choose
    release: str = ""


def local_build(sd_binary: Path) -> LocalBuild:
    """Read the note beside sd-cli (a missing or broken note means a hand-built CUDA sd-cli)."""
    try:
        data = json.loads((sd_binary.parent / LOCAL_BUILD_FILE).read_text())
    except (OSError, ValueError):
        return LocalBuild()
    if not isinstance(data, dict):
        return LocalBuild()
    backend = str(data.get("backend") or "").strip().lower()
    return LocalBuild(
        backend=backend if backend in LOCAL_BACKENDS else "cuda",
        device=str(data.get("device") or "").strip(),
        release=str(data.get("release") or "").strip(),
    )


def local_model_status(
    model_dir: Path, sd_binary: Path, model_key: str = DEFAULT_LOCAL_MODEL
) -> dict[str, Any]:
    """Whether sd-cli and one local model's files are installed."""
    model = local_model(model_key)
    missing = [name for name in model.files.values() if not (model_dir / name).is_file()]
    has_binary = sd_binary.is_file() and os.access(sd_binary, os.X_OK)
    if not has_binary:
        missing.insert(0, sd_binary.name)
    return {
        "installed": not missing,
        "missing": missing,
        "model": model.key,
        "label": model.label,
        "weight": model.weight,
    }


def local_model_ram_gb(model_key: str = DEFAULT_LOCAL_MODEL) -> float:
    """Free RAM a generation needs: the model's measured use plus headroom for the desktop."""
    return round(local_model(model_key).ram_gb + RAM_HEADROOM_GB, 1)


def _mem_available_gb(meminfo: Path = Path("/proc/meminfo")) -> float | None:
    try:
        for line in meminfo.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1048576  # KiB -> GiB, like LocalModel.ram_gb
    except (OSError, ValueError, IndexError):
        return None
    return None


def free_ram_gb() -> float | None:
    """RAM available to a new render now, in GiB (None if unknown)."""
    return _mem_available_gb()


def _cpu_times(stat: Path = Path("/proc/stat")) -> tuple[int, int] | None:
    """(idle, total) jiffies across all cores."""
    try:
        fields = [int(v) for v in stat.read_text().splitlines()[0].split()[1:]]
    except (OSError, ValueError, IndexError):
        return None
    return fields[3] + (fields[4] if len(fields) > 4 else 0), sum(fields[:8])


async def _cpu_busy_fraction(sample_s: float = 1.0) -> float:
    """Busy share of all CPU cores over a short sample (0.0 when it cannot be read)."""
    first = _cpu_times()
    await asyncio.sleep(sample_s)
    second = _cpu_times()
    if first is None or second is None or second[1] <= first[1]:
        return 0.0
    idle = second[0] - first[0]
    total = second[1] - first[1]
    return max(0.0, min(1.0, 1.0 - idle / total))


async def local_idle_reason(min_free_ram_gb: float, backend: str = "cuda") -> str | None:
    """None when the computer is mostly idle (CPU, GPU and RAM); otherwise why it isn't.

    `backend` is the kind of sd-cli installed (see local_build): it decides which graphics
    cards are asked whether they are busy.
    """
    try:
        load_per_cpu = os.getloadavg()[0] / max(1, os.cpu_count() or 1)
    except OSError:
        load_per_cpu = 0.0
    if load_per_cpu > IDLE_MAX_LOAD_PER_CPU:
        return f"waiting: the computer is busy (load {load_per_cpu:.0%} of its cores)"
    cpu = await _cpu_busy_fraction()
    if cpu > IDLE_MAX_CPU:
        return f"waiting: the CPU is busy ({cpu:.0%})"
    if await _gpu_busy(IDLE_MAX_GPU_PERCENT, backend):
        return "waiting: the GPU is busy"
    free = _mem_available_gb()
    if free is not None and free < min_free_ram_gb:
        return f"waiting: {free:.0f} GB of RAM free, {min_free_ram_gb:.0f} GB needed"
    return None


def _cooling_down(cooldowns: dict[str, float] | None, provider: str) -> bool:
    return cooldowns is not None and time.time() < cooldowns.get(provider, 0.0)


def _start_cooldown(cooldowns: dict[str, float] | None, provider: str, seconds: float = _QUOTA_COOLDOWN_S) -> None:
    if cooldowns is not None:
        cooldowns[provider] = time.time() + max(60.0, seconds)


def _seconds_until_utc_midnight() -> float:
    now = dt.datetime.now(dt.timezone.utc)
    tomorrow = (now + dt.timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
    return (tomorrow - now).total_seconds()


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
                            "Gemini image quota exceeded (HTTP 429): the free tier needs billing "
                            "for image models"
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


def _extract_cloudflare_image(body: bytes, content_type: str) -> bytes | None:
    """Workers AI returns raw image bytes or JSON with a base64 `image` (top level or in `result`)."""
    if content_type.startswith("image/"):
        return body or None
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    result = data.get("result") if isinstance(data.get("result"), dict) else data
    encoded = result.get("image") if isinstance(result, dict) else None
    if not isinstance(encoded, str) or not encoded:
        return None
    if encoded.startswith("data:") and "," in encoded:
        encoded = encoded.split(",", 1)[1]
    try:
        return base64.b64decode(encoded)
    except Exception:
        return None


def _cloudflare_error_text(body: bytes) -> str:
    try:
        data = json.loads(body.decode("utf-8"))
        errors = data.get("errors") if isinstance(data, dict) else None
        if errors and isinstance(errors[0], dict):
            return str(errors[0].get("message") or "")[:200]
    except (UnicodeDecodeError, json.JSONDecodeError):
        pass
    return body[:200].decode("utf-8", errors="replace")


async def _generate_via_cloudflare(
    session: aiohttp.ClientSession,
    *,
    account_id: str,
    api_token: str,
    prompt: str,
    cache_dir: Path,
    display_w: int,
    display_h: int,
    timeout_s: float,
    api_base: str = CLOUDFLARE_API_BASE,
    models: tuple[str, ...] = CLOUDFLARE_IMAGE_MODELS,
) -> GenerationResult:
    headers = {"Authorization": f"Bearer {api_token}"}
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    width, height = generation_size(display_w, display_h)
    last_error = ""
    for model in models:
        short = model.rsplit("/", 1)[-1]
        url = f"{api_base.rstrip('/')}/accounts/{account_id}/ai/run/{model}"
        seed = random.randint(1, 2**31 - 1)
        try:
            if short == "flux-1-schnell":  # JSON input, fixed 1024x1024 output
                request = session.post(
                    url, headers=headers, timeout=timeout,
                    json={"prompt": prompt[:2048], "steps": 8, "seed": seed},
                )
            else:  # FLUX.2 models take multipart form input
                # Text-only FormData is sent URL-encoded by default; FLUX.2 needs multipart.
                form = aiohttp.FormData(default_to_multipart=True)
                form.add_field("prompt", prompt[:2048])
                form.add_field("width", str(width))
                form.add_field("height", str(height))
                form.add_field("seed", str(seed))
                request = session.post(url, headers=headers, timeout=timeout, data=form)
            async with request as resp:
                status = resp.status
                content_type = resp.headers.get("Content-Type", "")
                body = await resp.read()
        except Exception as exc:
            LOG.warning("Cloudflare image request error (%s): %s", short, exc)
            last_error = f"Cloudflare {short} request failed: {exc}"
            continue

        if status >= 400:
            detail = _cloudflare_error_text(body)
            LOG.warning("Cloudflare %s failed HTTP %d: %s", short, status, detail)
            if status == 429 or "allocation" in detail.lower() or "neurons" in detail.lower():
                return GenerationResult(
                    image=None,
                    error="Cloudflare's free daily allowance is used up (resets 00:00 UTC)",
                    quota_exceeded=True,
                )
            if status in (401, 403):
                return GenerationResult(
                    image=None,
                    error=f"Cloudflare rejected the account ID or API token (HTTP {status})",
                )
            last_error = f"Cloudflare {short} failed (HTTP {status}): {detail}"
            continue

        raw_bytes = _extract_cloudflare_image(body, content_type)
        if not raw_bytes:
            last_error = f"Cloudflare {short} returned no image"
            continue
        uid = uuid.uuid4().hex[:12]
        dest_path = cache_dir / f"ai_gen_{uid}.jpg"
        dims = _decode_and_save_image(raw_bytes, dest_path)
        if dims is None:
            last_error = f"Cloudflare {short} image failed size/image validation"
            continue
        LOG.info("Generated AI wallpaper via Cloudflare %s (%dx%d -> %s)", short, *dims, dest_path.name)
        return GenerationResult(
            image=GeneratedImage(
                path=dest_path, provider="cloudflare", model=short,
                external_id=uid, width=dims[0], height=dims[1],
            )
        )
    return GenerationResult(image=None, error=last_error or "Cloudflare returned no image")


def _nvidia_all_suspended(pci_root: Path = Path("/sys/bus/pci/devices")) -> bool:
    """True when at least one NVIDIA PCI GPU exists and all of them are in RTD3 suspended state."""
    try:
        devices = list(pci_root.iterdir())
    except OSError:
        return False
    found_nvidia = False
    for dev in devices:
        try:
            vendor = (dev / "vendor").read_text().strip().lower()
            pci_class = (dev / "class").read_text().strip().lower()
        except OSError:
            continue
        if vendor != "0x10de" or not pci_class.startswith(("0x0300", "0x0302")):
            continue
        found_nvidia = True
        try:
            status = (dev / "power" / "runtime_status").read_text().strip().lower()
        except OSError:
            return False
        if status != "suspended":
            return False
    return found_nvidia


async def _gpu_busy(threshold: int = 40, backend: str = "cuda") -> bool:
    """True when a graphics card the local model would use is already working hard (a game, a
    render): don't pile on.

    A CUDA build only ever uses NVIDIA cards and a ROCm build only AMD ones. A Vulkan build can
    land on any card, so every card is asked. A processor-only build uses none.
    """
    if backend in ("cuda", "vulkan") and await _nvidia_busy(threshold):
        return True
    if backend == "rocm":
        return await gpu.any_busy(threshold, {"amd"})
    if backend == "vulkan":
        return await gpu.any_busy(threshold, {"amd", "intel"})
    return False


async def _nvidia_busy(threshold: int = 40) -> bool:
    """True when an NVIDIA card (proprietary driver) is at or above `threshold` percent."""
    if _nvidia_all_suspended():
        return False
    exe = shutil.which("nvidia-smi")
    if not exe:
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            exe, "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
    except (OSError, asyncio.TimeoutError):
        return False
    values = [int(v) for v in out.decode().split() if v.strip().isdigit()]
    return any(v >= threshold for v in values)


async def _terminate_process_group(
    proc: asyncio.subprocess.Process, grace_s: float = 5.0
) -> None:
    """Gracefully terminate a subprocess's session/process group, escalating to SIGKILL."""
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=max(0.0, grace_s))
        return
    except asyncio.TimeoutError:
        pass
    if proc.returncode is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            await proc.wait()
        except Exception:
            pass


def _local_lock() -> asyncio.Lock:
    global _LOCAL_LOCK
    if _LOCAL_LOCK is None:
        _LOCAL_LOCK = asyncio.Lock()  # one local generation at a time; it uses the whole GPU
    return _LOCAL_LOCK


def local_generation_command(
    sd_binary: Path,
    model_dir: Path,
    prompt: str,
    out_png: Path,
    width: int,
    height: int,
    seed: int,
    model_key: str = DEFAULT_LOCAL_MODEL,
    build: LocalBuild | None = None,
) -> list[str]:
    """sd-cli arguments sized for an 8 GB GPU (weights offloaded to RAM, flash attention; renders
    above about 2 MP decode the image in VAE tiles, as the 2560x1600 tests of 2026-12-03 did).

    Flash attention is only asked for on CUDA, where it was measured: sd-cli's help warns it can
    crash on a backend without it, so other builds keep sd-cli's own choice. A device chosen with
    `local-ai use` is passed as --backend; otherwise sd-cli picks one graphics card itself.
    """
    build = build or LocalBuild()
    model = local_model(model_key)
    tiling = ["--vae-tiling"] if width * height > VAE_TILING_ABOVE_PX else []
    flash = ["--diffusion-fa"] if build.backend == "cuda" else []
    device = ["--backend", build.device] if build.device else []
    return [
        str(sd_binary),
        "--diffusion-model", str(model_dir / model.files["diffusion"]),
        "--llm", str(model_dir / model.files["llm"]),
        "--vae", str(model_dir / model.files["vae"]),
        "-p", prompt,
        "--cfg-scale", f"{model.cfg_scale:g}",
        "--steps", str(model.steps),
        "-W", str(width),
        "-H", str(height),
        "--seed", str(seed),
        "--offload-to-cpu",
        *flash,
        *device,
        *tiling,
        "-o", str(out_png),
    ]


async def _generate_via_local(
    *,
    sd_binary: Path,
    model_dir: Path,
    prompt: str,
    cache_dir: Path,
    display_w: int,
    display_h: int,
    timeout_s: float | None = None,
    power_dir: Path = POWER_SUPPLY_DIR,
    model_key: str = DEFAULT_LOCAL_MODEL,
    megapixels: float | None = None,
    cancel_event: asyncio.Event | None = None,
) -> GenerationResult:
    """Draw with sd-cli at about 2 MP, or up to `megapixels` (capped by the screen and the model)."""
    if cancel_event is not None and cancel_event.is_set():
        return GenerationResult(image=None, error="cancelled: user returned", cancelled=True)
    if not is_on_ac_power(power_dir):
        return GenerationResult(image=None, error="skipped on battery power")
    status = local_model_status(model_dir, sd_binary, model_key)
    if not status["installed"] and model_key != DEFAULT_LOCAL_MODEL:
        light = local_model_status(model_dir, sd_binary, DEFAULT_LOCAL_MODEL)
        if light["installed"]:  # the chosen heavy model is not downloaded: use the light one
            LOG.info("%s is not installed; using %s", status["label"], light["label"])
            model_key, status = DEFAULT_LOCAL_MODEL, light
    if not status["installed"]:
        return GenerationResult(image=None, error="not installed (" + ", ".join(status["missing"]) + ")")
    model = local_model(model_key)
    build = local_build(sd_binary)
    busy = await local_idle_reason(local_model_ram_gb(model.key), build.backend)
    if busy:
        return GenerationResult(image=None, error=busy)
    if cancel_event is not None and cancel_event.is_set():
        return GenerationResult(image=None, error="cancelled: user returned", cancelled=True)
    timeout_s = timeout_s or model.timeout_s * LOCAL_TIMEOUT_SCALE.get(build.backend, 1.0)

    width, height = generation_size(
        display_w, display_h, megapixels=local_render_mp(model.key, display_w, display_h, megapixels)
    )
    uid = uuid.uuid4().hex[:12]
    out_png = cache_dir / f"ai_local_{uid}.png"
    cmd = local_generation_command(
        sd_binary, model_dir, prompt, out_png, width, height, random.randint(1, 2**31 - 1), model.key,
        build=build,
    )
    started = time.monotonic()
    async with _local_lock():
        if cancel_event is not None and cancel_event.is_set():
            return GenerationResult(image=None, error="cancelled: user returned", cancelled=True)
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        comm_task = asyncio.create_task(proc.communicate())
        cancel_task = (
            asyncio.create_task(cancel_event.wait())
            if cancel_event is not None
            else None
        )
        try:
            if cancel_task is not None:
                done, _pending = await asyncio.wait(
                    {comm_task, cancel_task},
                    timeout=timeout_s,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if cancel_task in done:
                    if not comm_task.done():
                        comm_task.cancel()
                    try:
                        await comm_task
                    except (asyncio.CancelledError, Exception):
                        pass
                    await _terminate_process_group(proc)
                    out_png.unlink(missing_ok=True)
                    return GenerationResult(
                        image=None, error="cancelled: user returned", cancelled=True
                    )
                if comm_task in done:
                    cancel_task.cancel()
                    try:
                        await cancel_task
                    except asyncio.CancelledError:
                        pass
                    output, _ = comm_task.result()
                else:
                    comm_task.cancel()
                    cancel_task.cancel()
                    for t in (comm_task, cancel_task):
                        try:
                            await t
                        except (asyncio.CancelledError, Exception):
                            pass
                    await _terminate_process_group(proc)
                    out_png.unlink(missing_ok=True)
                    return GenerationResult(image=None, error=f"timed out after {int(timeout_s)} s")
            else:
                try:
                    output, _ = await asyncio.wait_for(comm_task, timeout=timeout_s)
                except asyncio.TimeoutError:
                    await _terminate_process_group(proc)
                    out_png.unlink(missing_ok=True)
                    return GenerationResult(image=None, error=f"timed out after {int(timeout_s)} s")
        except asyncio.CancelledError:
            for t in (comm_task, cancel_task):
                if t is not None and not t.done():
                    t.cancel()
            for t in (comm_task, cancel_task):
                if t is not None:
                    try:
                        await t
                    except (asyncio.CancelledError, Exception):
                        pass
            await _terminate_process_group(proc)
            out_png.unlink(missing_ok=True)
            raise
    if proc.returncode != 0 or not out_png.is_file():
        tail = [ln for ln in (output or b"").decode("utf-8", "replace").splitlines() if ln.strip()][-2:]
        out_png.unlink(missing_ok=True)
        return GenerationResult(image=None, error="failed: " + " | ".join(tail)[:240])

    raw_bytes = out_png.read_bytes()
    out_png.unlink(missing_ok=True)
    dest_path = cache_dir / f"ai_gen_{uid}.jpg"
    dims = _decode_and_save_image(raw_bytes, dest_path)
    if dims is None:
        return GenerationResult(image=None, error="image failed size/image validation")
    LOG.info(
        "Generated AI wallpaper locally with %s (%dx%d in %.0f s -> %s)",
        model.label, dims[0], dims[1], time.monotonic() - started, dest_path.name,
    )
    return GenerationResult(
        image=GeneratedImage(
            path=dest_path, provider="local", model=model.key,
            external_id=uid, width=dims[0], height=dims[1],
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
    cloudflare_account_id: str | None = None,
    cloudflare_api_token: str | None = None,
    cloudflare_api_base: str = CLOUDFLARE_API_BASE,
    local_sd_binary: Path | None = None,
    local_model_dir: Path | None = None,
    local_timeout_s: float | None = None,
    local_model_key: str = DEFAULT_LOCAL_MODEL,
    local_megapixels: float | None = None,
    power_dir: Path = POWER_SUPPLY_DIR,
    cooldowns: dict[str, float] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> GenerationResult:
    """Try each configured generator in turn: Gemini, OpenAI, Cloudflare, then the local model.

    On failure the error lists what each provider said, e.g.
    "Gemini: quota … · Cloudflare: … · Local model: skipped on battery power".
    """
    if cancel_event is not None and cancel_event.is_set():
        return GenerationResult(image=None, error="cancelled: user returned", cancelled=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    aspect_ratio = choose_aspect_ratio(display_w, display_h)
    failures: list[str] = []
    saw_quota = False

    async def attempt(name: str, label: str, coro: Any, cooldown_s: float = _QUOTA_COOLDOWN_S) -> GenerationResult | None:
        nonlocal saw_quota
        res: GenerationResult = await coro
        if res.image is not None or res.cancelled:
            return res
        failures.append(f"{label}: {res.error or 'no image'}")
        if res.quota_exceeded:
            saw_quota = True
            _start_cooldown(cooldowns, name, cooldown_s)
        return None

    gemini = (gemini_api_key or "").strip()
    if gemini and not _cooling_down(cooldowns, "gemini"):
        got = await attempt("gemini", "Gemini", _generate_via_gemini(
            session, api_key=gemini, model=model, prompt=prompt, cache_dir=cache_dir,
            aspect_ratio=aspect_ratio, timeout_s=timeout_s,
        ))
        if got:
            return got

    openai = (openai_api_key or "").strip()
    if openai and not _cooling_down(cooldowns, "openai"):
        got = await attempt("openai", "OpenAI", _generate_via_openai(
            session, api_key=openai, base_url=openai_base_url, prompt=prompt,
            cache_dir=cache_dir, timeout_s=timeout_s,
        ))
        if got:
            return got

    cf_account, cf_token = (cloudflare_account_id or "").strip(), (cloudflare_api_token or "").strip()
    if cf_account and cf_token and not _cooling_down(cooldowns, "cloudflare"):
        got = await attempt("cloudflare", "Cloudflare", _generate_via_cloudflare(
            session, account_id=cf_account, api_token=cf_token, prompt=prompt, cache_dir=cache_dir,
            display_w=display_w, display_h=display_h, timeout_s=max(timeout_s, 90.0),
            api_base=cloudflare_api_base,
        ), cooldown_s=_seconds_until_utc_midnight())
        if got:
            return got

    if local_sd_binary is not None and local_model_dir is not None:
        got = await attempt("local", "Local model", _generate_via_local(
            sd_binary=local_sd_binary, model_dir=local_model_dir, prompt=prompt,
            cache_dir=cache_dir, display_w=display_w, display_h=display_h,
            timeout_s=local_timeout_s, power_dir=power_dir, model_key=local_model_key,
            megapixels=local_megapixels, cancel_event=cancel_event,
        ))
        if got:
            return got

    error = " · ".join(failures) if failures else "No image generator is set up"
    return GenerationResult(image=None, error=error, quota_exceeded=saw_quota)


async def generate_ai_wallpaper(
    session: aiohttp.ClientSession,
    *,
    prompt: str,
    cache_dir: Path,
    **kwargs: Any,
) -> GeneratedImage | None:
    """Generate a high-res landscape AI wallpaper with the first generator that succeeds."""
    outcome = await generate_ai_wallpaper_detailed(session, prompt=prompt, cache_dir=cache_dir, **kwargs)
    return outcome.image
