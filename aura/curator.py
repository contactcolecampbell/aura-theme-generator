"""Conversational AI curator logic with visual grounding and anti-corner query planning."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import aiohttp

from aura.intelligence import (
    _META_QUERY_WORDS,
    apply_steer_deterministic,
    build_deterministic_queries,
    extract_keywords,
    sanitize_search_query,
)
from aura.llm import LLMClient

LOG = logging.getLogger(__name__)

_VALID_ACTIONS = frozenset({"refresh_picks", "broaden_search", "update_rules", "none"})
_RESET_RE = re.compile(
    r"\b(?:reset|clear|broaden|variety|diversify|unstick|stuck|corner|wider|start over)\b",
    re.IGNORECASE,
)
_BAN_RE = re.compile(
    r"\b(?:ban|skip|dislike|hate|awful|terrible|remove this|get rid of)\b",
    re.IGNORECASE,
)
_FAV_RE = re.compile(
    r"\b(?:favorite|favourite|love this|keep this|save this|heart this)\b",
    re.IGNORECASE,
)
_PICK_RE = re.compile(
    r"\b(?:show|find|pick|picks|suggest|options|more|give|fetch|refresh|new|try|generate|create|imagine)\b",
    re.IGNORECASE,
)

_SAVE_THEME_RE = re.compile(
    r"\bsave\s+(?:this(?:\s+vibe)?|the\s+(?:current\s+)?vibe|(?:this\s+|the\s+|current\s+)?vibe)?\s*as\s+(?P<name>[^,.;!?\n(]+)",
    re.IGNORECASE,
)
_SAVE_LINKED_RE = re.compile(r"\b(?:playlist|album|follow(?:ing)?)\b", re.IGNORECASE)
_IGNORE_SOURCE_RE = re.compile(
    r"\b(?:not\s+music|ignore\s+this\s+(?:channel|source|track|tab|app)|stop\s+syncing\s+(?:to|with)\s+this)\b",
    re.IGNORECASE,
)
_WARMER_RE = re.compile(r"\b(?:warmer|more\s+warm(?:th)?)\b", re.IGNORECASE)
_COOLER_RE = re.compile(r"\b(?:cooler|more\s+cool)\b", re.IGNORECASE)
_MORE_ENERGY_RE = re.compile(r"\b(?:more\s+energetic|more\s+energy|energi[sz]e)\b", re.IGNORECASE)
_CALMER_RE = re.compile(r"\b(?:calmer|less\s+energetic|less\s+energy)\b", re.IGNORECASE)
_SHIFT_FAST_RE = re.compile(r"\b(?:shift\s+faster|react\s+faster|reactive|more\s+reactive)\b", re.IGNORECASE)
_SHIFT_SLOW_RE = re.compile(
    r"\b(?:shift\s+slower|react\s+slower|less\s+reactive|slower|keep\s+it\s+calm|stay\s+calm)\b",
    re.IGNORECASE,
)
_IGNORE_SOLAR_RE = re.compile(r"\b(?:ignore\s+(?:the\s+)?time\s+of\s+day|follow\s+(?:the\s+)?music\s+light)\b", re.IGNORECASE)
_FOLLOW_SOLAR_RE = re.compile(r"\b(?:follow|respect|use)\s+(?:the\s+)?(?:time\s+of\s+day|sun(?:light)?)\b", re.IGNORECASE)
_MUSIC_FILLER = frozenset(
    "make set please the accents accent and a bit little more it this them colors colours palette lot to be feel "
    "feeling can you could now just also but then".split()
)
_MUSIC_STEP = 0.2


def _clamp_num(val: Any, lo: float, hi: float) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        x = float(val)
    except (TypeError, ValueError):
        return None
    if x != x or x in (float("inf"), float("-inf")):
        return None
    return max(lo, min(hi, x))


def _sanitize_music_overrides(raw: Any) -> dict[str, Any]:
    """Clamp/validate steering overrides for live music styling."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key, lo, hi in (
        ("warmth_bias", -0.5, 0.5),
        ("energy_bias", -0.5, 0.5),
        ("shift_sensitivity", 0.0, 1.0),
        ("album_art_weight", 0.0, 1.0),
    ):
        val = _clamp_num(raw.get(key), lo, hi)
        if val is not None:
            out[key] = round(val, 3)
    solar = raw.get("override_solar")
    if isinstance(solar, bool):
        out["override_solar"] = solar
    elif isinstance(solar, str) and solar.strip().lower() in ("true", "false"):
        out["override_solar"] = solar.strip().lower() == "true"
    return out


def _current_music_overrides(music_config: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(music_config, dict):
        return {}
    nested = music_config.get("music_overrides")
    return _sanitize_music_overrides(nested if isinstance(nested, dict) else music_config)


def _clean_theme_name(raw: Any) -> str:
    name = re.sub(r"\s+", " ", str(raw or "")).strip(" \t\"'`.,;:!?")
    return name[:60].strip()


def _parse_music_commands(msg: str, music_config: dict[str, Any] | None) -> dict[str, Any]:
    """Deterministically parse live-music steering phrases; returns overrides, save/ignore flags and leftover text."""
    base = _current_music_overrides(music_config)
    overrides: dict[str, Any] = {}
    remainder = msg
    notes: list[str] = []

    def _strip(rx: re.Pattern[str]) -> None:
        nonlocal remainder
        remainder = rx.sub(" ", remainder)

    ignore = bool(_IGNORE_SOURCE_RE.search(msg))
    if ignore:
        _strip(_IGNORE_SOURCE_RE)
        notes.append("stop syncing to this source")

    save_name = ""
    save_mode = ""
    save_m = _SAVE_THEME_RE.search(msg)
    if save_m:
        candidate_name = _clean_theme_name(save_m.group("name"))
        if candidate_name.lower() not in {
            "favorite",
            "favourite",
            "favorites",
            "favourites",
            "a favorite",
            "a favourite",
        }:
            save_name = candidate_name
        if save_name:
            save_mode = "linked" if _SAVE_LINKED_RE.search(msg) else "snapshot"
            remainder = remainder.replace(save_m.group(0), " ")
            notes.append(f"save this vibe as '{save_name}'")

    def _bump(key: str, delta: float, lo: float, hi: float) -> float:
        current = overrides.get(key, base.get(key, 0.0 if lo < 0 else 0.5))
        return round(max(lo, min(hi, float(current) + delta)), 3)

    if _WARMER_RE.search(msg) and not _COOLER_RE.search(msg):
        overrides["warmth_bias"] = _bump("warmth_bias", _MUSIC_STEP, -0.5, 0.5)
        notes.append("warmer accents")
        _strip(_WARMER_RE)
    elif _COOLER_RE.search(msg) and not _WARMER_RE.search(msg):
        overrides["warmth_bias"] = _bump("warmth_bias", -_MUSIC_STEP, -0.5, 0.5)
        notes.append("cooler accents")
        _strip(_COOLER_RE)

    if _MORE_ENERGY_RE.search(msg) and not _CALMER_RE.search(msg):
        overrides["energy_bias"] = _bump("energy_bias", _MUSIC_STEP, -0.5, 0.5)
        notes.append("more energetic")
        _strip(_MORE_ENERGY_RE)
    elif _CALMER_RE.search(msg) and not _MORE_ENERGY_RE.search(msg):
        overrides["energy_bias"] = _bump("energy_bias", -_MUSIC_STEP, -0.5, 0.5)
        notes.append("calmer")
        _strip(_CALMER_RE)

    if _SHIFT_FAST_RE.search(msg):
        overrides["shift_sensitivity"] = 0.85
        notes.append("shift faster with the music")
        _strip(_SHIFT_FAST_RE)
    elif _SHIFT_SLOW_RE.search(msg):
        overrides["shift_sensitivity"] = 0.25
        notes.append("shift more slowly")
        _strip(_SHIFT_SLOW_RE)

    if _IGNORE_SOLAR_RE.search(msg):
        overrides["override_solar"] = True
        notes.append("follow music light over time of day")
        _strip(_IGNORE_SOLAR_RE)
    elif _FOLLOW_SOLAR_RE.search(msg):
        overrides["override_solar"] = False
        notes.append("follow time of day")
        _strip(_FOLLOW_SOLAR_RE)

    tokens = [t for t in re.findall(r"[A-Za-z][A-Za-z'-]*", remainder) if t.lower() not in _MUSIC_FILLER]
    leftover = " ".join(tokens) if tokens else ""
    found = bool(overrides or save_name or ignore)
    return {
        "found": found,
        "overrides": overrides,
        "save_theme_name": save_name,
        "save_theme_mode": save_mode,
        "ignore_current_source": ignore,
        "visual_message": leftover if found else msg,
        "notes": notes,
    }


def _music_active(
    theme: dict[str, Any] | None,
    music_state: dict[str, Any] | None,
) -> bool:
    if isinstance(music_state, dict) and music_state.get("enabled") is False:
        return False
    th = theme or {}
    if str(th.get("kind") or "") == "music":
        return True
    mcfg = th.get("music")
    return isinstance(mcfg, dict) and bool(mcfg.get("react_to_music"))


def _compact_music_context(obj: Any, depth: int = 0) -> Any:
    """Shrink music state/config into small JSON-safe context for the LLM."""
    if isinstance(obj, dict):
        if depth >= 2:
            return None
        return {str(k)[:40]: _compact_music_context(v, depth + 1) for k, v in list(obj.items())[:20]}
    if isinstance(obj, (list, tuple, set)):
        return [_compact_music_context(v, depth + 1) for v in list(obj)[:8]]
    if isinstance(obj, float):
        return round(obj, 3)
    if isinstance(obj, (int, bool)) or obj is None:
        return obj
    return str(obj)[:120]


def _clean_str_list(raw: Any, limit: int = 8) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        s = re.sub(r"\s+", " ", str(item or "")).strip()[:80]
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
            if len(out) >= limit:
                break
    return out


def _sanitize_phase_queries(
    raw_queries: Any,
    fallback_queries: dict[str, list[str]],
) -> dict[str, list[str]]:
    raw = raw_queries if isinstance(raw_queries, dict) else {}
    out: dict[str, list[str]] = {}
    for phase in ("day", "twilight", "night"):
        vals = raw.get(phase)
        cleaned: list[str] = []
        seen: set[str] = set()
        if isinstance(vals, list):
            for item in vals:
                sq = sanitize_search_query(str(item or ""), max_words=4)
                if sq and sq.lower() not in seen:
                    seen.add(sq.lower())
                    cleaned.append(sq)
                if len(cleaned) >= 6:
                    break
        if not cleaned:
            fb = list(fallback_queries.get(phase) or [])
            cleaned = [sanitize_search_query(x, max_words=4) for x in fb if sanitize_search_query(x, max_words=4)][:6]
        if not cleaned:
            cleaned = ["mountain landscape"]
        out[phase] = cleaned
    return out


def _deterministic_curator_fallback(
    *,
    user_message: str,
    theme_prompt: str,
    taste: dict[str, Any],
    queries: dict[str, Any],
    music_active: bool = False,
    music_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    msg = user_message.strip()
    music_cmd: dict[str, Any] = {
        "found": False,
        "overrides": {},
        "save_theme_name": "",
        "save_theme_mode": "",
        "ignore_current_source": False,
        "visual_message": msg,
        "notes": [],
    }
    if music_active:
        music_cmd = _parse_music_commands(msg, music_config)
    ban_current = bool(_BAN_RE.search(msg))
    fav_current = bool(_FAV_RE.search(msg)) and not ban_current and not music_cmd["save_theme_name"]
    music_extra: dict[str, Any] = {
        "music_overrides": dict(music_cmd["overrides"]),
        "save_theme_name": music_cmd["save_theme_name"],
        "save_theme_mode": music_cmd["save_theme_mode"],
        "ignore_current_source": bool(music_cmd["ignore_current_source"]),
    }
    if music_cmd["found"]:
        # Music-control phrases must not pollute the visual lens; only leftover subject words steer it.
        msg = music_cmd["visual_message"]
        visual_ask = bool(extract_keywords(msg, limit=3)) if msg else False
        updated_taste = apply_steer_deterministic(taste, msg) if visual_ask else dict(taste)
        sanitized_q = _sanitize_phase_queries(
            build_deterministic_queries(theme_prompt, updated_taste),
            build_deterministic_queries(theme_prompt, updated_taste),
        )
        action = "refresh_picks" if (visual_ask and not music_cmd["ignore_current_source"]) else "none"
        reply = "Got it — " + ", ".join(music_cmd["notes"]) + "."
        return {
            "reply": reply[:400],
            "action": action,
            "reset_filters": False,
            "search_queries": sanitized_q,
            "aesthetic_rubric": list(updated_taste.get("aesthetic_rubric") or []),
            "subject_boosts": list(updated_taste.get("subject_boosts") or []),
            "avoid_subjects": list(updated_taste.get("avoid_subjects") or []),
            "ban_current": ban_current,
            "favorite_current": fav_current,
            "provider": "deterministic",
            **music_extra,
        }
    wants_reset = bool(_RESET_RE.search(msg))

    if wants_reset:
        # Preserve only explicit concrete avoid subjects if mentioned right now, otherwise reset narrow lock-ins
        base_taste: dict[str, Any] = {
            "likes": [],
            "dislikes": [],
            "boost_tags": [],
            "avoid_tags": [],
            "aesthetic_rubric": list(taste.get("aesthetic_rubric") or [])[:4],
            "subject_boosts": [],
            "avoid_subjects": [],
            "steering_notes": [],
        }
        # Also apply any new clause after "and show me ..."
        show_split = re.split(r"\b(?:and show|show me|find me|with)\b", msg, maxsplit=1, flags=re.IGNORECASE)
        tail = show_split[1].strip() if len(show_split) > 1 else ""
        if tail:
            kws = [
                k for k in extract_keywords(tail, limit=5) if k.lower() not in _META_QUERY_WORDS
            ]
            if kws:
                base_taste["subject_boosts"] = kws[:4]
                base_taste["boost_tags"] = kws[:4]
            rubric_terms = [
                k for k in extract_keywords(tail, limit=6) if k.lower() in _META_QUERY_WORDS
            ]
            if rubric_terms:
                base_taste["aesthetic_rubric"] = rubric_terms[:6]

        fresh_q = build_deterministic_queries(theme_prompt, base_taste)
        # If user named distinct alternatives (e.g. "alpine skiing or snowy chalet"), ensure both appear as separate clean queries
        alt_clauses = re.split(r"\bor\b|,", tail or "", flags=re.IGNORECASE)
        alt_queries = [sanitize_search_query(c, max_words=3) for c in alt_clauses if sanitize_search_query(c, max_words=3)]
        if alt_queries:
            fresh_q["day"] = list(dict.fromkeys(alt_queries + fresh_q["day"]))[:6]
            fresh_q["twilight"] = list(dict.fromkeys([f"{alt_queries[0]} sunset"] + fresh_q["twilight"]))[:6]
            fresh_q["night"] = list(dict.fromkeys([f"{alt_queries[0]} night"] + fresh_q["night"]))[:6]

        return {
            "reply": "Reset narrow search filters and refreshed clean photographic queries for your theme.",
            "action": "broaden_search",
            "reset_filters": True,
            "search_queries": _sanitize_phase_queries(fresh_q, fresh_q),
            "aesthetic_rubric": base_taste["aesthetic_rubric"],
            "subject_boosts": base_taste["subject_boosts"],
            "avoid_subjects": base_taste["avoid_subjects"],
            "ban_current": ban_current,
            "favorite_current": fav_current,
            "provider": "deterministic",
            **music_extra,
        }

    updated_taste = apply_steer_deterministic(taste, msg)
    fresh_q = build_deterministic_queries(theme_prompt, updated_taste)
    sanitized_q = _sanitize_phase_queries(fresh_q, fresh_q)
    wants_picks = bool(_PICK_RE.search(msg) or ban_current or extract_keywords(msg, limit=3))

    return {
        "reply": "Updated visual preferences and gathered fresh matching options below.",
        "action": "refresh_picks" if wants_picks else "none",
        "reset_filters": False,
        "search_queries": sanitized_q,
        "aesthetic_rubric": list(updated_taste.get("aesthetic_rubric") or []),
        "subject_boosts": list(updated_taste.get("subject_boosts") or []),
        "avoid_subjects": list(updated_taste.get("avoid_subjects") or []),
        "ban_current": ban_current,
        "favorite_current": fav_current,
        "provider": "deterministic",
        **music_extra,
    }


async def run_curator_turn(
    llm: LLMClient,
    session: aiohttp.ClientSession,
    *,
    user_message: str,
    theme: dict[str, Any],
    taste: dict[str, Any],
    queries: dict[str, Any],
    current_wp: dict[str, Any] | None,
    current_image_jpeg: bytes | None,
    solar_phase: str,
    is_dark: bool,
    chat_history: list[dict[str, Any]],
    ai_wallpapers_enabled: bool = False,
    music_state: dict[str, Any] | None = None,
    music_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one conversational wallpaper-curator turn, returning structured actions and sanitized queries."""
    theme_prompt = str(theme.get("prompt") or theme.get("name") or "alpine landscape")
    music_on = _music_active(theme, music_state)
    fallback = _deterministic_curator_fallback(
        user_message=user_message,
        theme_prompt=theme_prompt,
        taste=taste,
        queries=queries,
        music_active=music_on,
        music_config=music_config,
    )

    if llm.resolve_backend()[0] == "none":
        return fallback

    system_prompt = (
        "You are Aura's interactive desktop wallpaper curator embedded in the user's KDE Plasma panel.\n"
        "You can see the current wallpaper (if attached) and help the user steer, broaden, critique, or refresh options.\n"
        "CRITICAL RULES FOR PREVENTING SEARCH LOCK-IN:\n"
        "1. NEVER put abstract vibes, critiques, or meta words into search_queries "
        "(forbidden in queries: nice, scene, emotions, modern, crisp, clean, mood, shot, photo, wallpaper, reset, narrow, filters, show, variety).\n"
        "2. Every query in search_queries.{day,twilight,night} MUST be 2 to 4 concrete visual subjects/settings/lighting terms. "
        "Match lighting strictly by phase: 'day' queries use sunlit/daylight/morning cues, 'twilight' uses sunset/dusk/alpenglow cues, "
        "and 'night' MUST include explicit nighttime lighting words (e.g. 'night', 'moonlight', 'stars', 'floodlit', 'lit chalet night') — "
        "NEVER put un-qualified daytime terms into search_queries.night.\n"
        "3. Put stylistic/compositional taste rules and coherence/quality checks in aesthetic_rubric (used by vision vetting, not search APIs).\n"
        "4. Put tangible subjects to encourage/avoid in subject_boosts / avoid_subjects ONLY when the user truly wants or dislikes that subject overall; when the user complains about a broken detail or defect in a single image (e.g. floating lights, mismatched tram wheels, incoherent vehicle hull), record a quality/coherence rule in aesthetic_rubric instead of banning the whole subject or trapping future prompts.\n"
        "5. Choose action:\n"
        '   - "broaden_search": user asks to reset filters, unstick, get variety, or broaden results (set reset_filters=true if clearing old narrow rules).\n'
        '   - "refresh_picks": user asks for new picks, describes a visual change, dislikes/bans the current image, or steers subjects.\n'
        '   - "update_rules": user only states a standing visual preference.\n'
        '   - "none": purely informational question where current pool/picks should stay unchanged.\n'
        "6. If the user asks to generate an AI wallpaper: when ai_wallpapers_enabled is true in state, "
        'choose action="refresh_picks" and mention that a custom AI-generated pick will be included alongside real photos; '
        "when false, explain they can enable 'Mix AI-generated wallpapers with real photos' in the Settings tab.\n"
        "Return STRICT JSON matching this exact schema:\n"
        "{\n"
        '  "reply": "1-2 concise friendly sentences",\n'
        '  "action": "refresh_picks" | "broaden_search" | "update_rules" | "none",\n'
        '  "reset_filters": false,\n'
        '  "search_queries": {"day": ["..."], "twilight": ["..."], "night": ["..."]},\n'
        '  "aesthetic_rubric": ["..."],\n'
        '  "subject_boosts": ["..."],\n'
        '  "avoid_subjects": ["..."],\n'
        '  "ban_current": false,\n'
        '  "favorite_current": false\n'
        "}"
    )
    if music_on:
        system_prompt += (
            "\n\nLIVE MUSIC MODE IS ACTIVE:\n"
            "Live music supplies the dynamic MOOD stream (palette warmth/energy, wallpaper saturation/busyness/hue); "
            "the user's chat shapes the visual LENS: subjects, settings, and style that search_queries, subject_boosts, "
            "avoid_subjects and aesthetic_rubric should express. Never put song titles, artist names, or mood adjectives "
            "into search_queries; keep them concrete visual subjects.\n"
            "Optionally set music_overrides (omit keys you do not change): "
            '{"warmth_bias": -0.5..0.5 (negative cooler, positive warmer), "energy_bias": -0.5..0.5, '
            '"shift_sensitivity": 0..1 (how fast visuals follow the music), "override_solar": true|false '
            "(true = music light overrides time of day), \"album_art_weight\": 0..1}.\n"
            'If the user asks to save the current music vibe as a theme, set save_theme_name and save_theme_mode: '
            '"snapshot" (freeze today\'s vibe) or "linked" (keep following the playlist/album/music). Otherwise leave '
            'save_theme_name "" and save_theme_mode "".\n'
            "If the user says the current track/channel/source is not music or asks to stop syncing to it, "
            'set ignore_current_source=true and action="none".\n'
            "Also include these keys in the JSON: "
            '"music_overrides": {}, "save_theme_name": "", "save_theme_mode": "", "ignore_current_source": false.'
        )

    messages: list[dict[str, str]] = []
    for past in chat_history[-8:]:
        role = str(past.get("role") or "")
        text = str(past.get("text") or "").strip()
        if role in ("user", "assistant") and text:
            messages.append({"role": role, "content": text[:500]})

    context_obj = {
        "theme_name": theme.get("name"),
        "theme_prompt": theme_prompt,
        "solar_phase": solar_phase,
        "prefer_dark": bool(is_dark),
        "ai_wallpapers_enabled": bool(ai_wallpapers_enabled),
        "current_wallpaper": (
            {
                "id": current_wp.get("id"),
                "title": current_wp.get("title"),
                "source": current_wp.get("source"),
                "tags": (current_wp.get("tags") or [])[:8],
            }
            if current_wp
            else None
        ),
        "current_taste": {
            "aesthetic_rubric": taste.get("aesthetic_rubric") or [],
            "subject_boosts": taste.get("subject_boosts") or [],
            "avoid_subjects": taste.get("avoid_subjects") or [],
            "steering_notes": taste.get("steering_notes") or [],
        },
        "current_queries": {
            k: (queries.get(k) or [])[:5] for k in ("day", "twilight", "night")
        },
        "user_message": user_message,
    }
    if music_on:
        context_obj["music_state"] = _compact_music_context(music_state or theme.get("music") or {})
        context_obj["music_config"] = _compact_music_context(music_config or {})
        context_obj["theme_kind"] = theme.get("kind")
    messages.append(
        {
            "role": "user",
            "content": (
                f"User message: {user_message}\n\n"
                f"Current Aura state (JSON):\n{json.dumps(context_obj, ensure_ascii=True)}"
            ),
        }
    )

    parsed, provider = await llm.chat_json(
        session,
        system_prompt=system_prompt,
        messages=messages,
        image_jpeg_bytes=current_image_jpeg,
        temperature=0.35,
        timeout_s=28.0,
        thinking="low",
    )
    if not parsed:
        return fallback

    action = str(parsed.get("action") or "refresh_picks").strip()
    if action not in _VALID_ACTIONS:
        action = fallback["action"]

    reset_filters = bool(parsed.get("reset_filters", fallback["reset_filters"]))
    reply = str(parsed.get("reply") or "").strip()[:400] or fallback["reply"]

    rubric = _clean_str_list(parsed.get("aesthetic_rubric"), limit=8)
    if not rubric and not reset_filters:
        rubric = list(fallback["aesthetic_rubric"])

    subject_boosts = [
        x for x in _clean_str_list(parsed.get("subject_boosts"), limit=8)
        if x.lower() not in _META_QUERY_WORDS
    ]
    avoid_subjects = _clean_str_list(parsed.get("avoid_subjects"), limit=10)

    det_seed_taste = {
        "boost_tags": subject_boosts,
        "subject_boosts": subject_boosts,
        "avoid_tags": avoid_subjects,
        "avoid_subjects": avoid_subjects,
    }
    det_fallback_q = build_deterministic_queries(theme_prompt, det_seed_taste)
    sanitized_q = _sanitize_phase_queries(parsed.get("search_queries"), det_fallback_q)

    music_overrides: dict[str, Any] = {}
    save_name = ""
    save_mode = ""
    ignore_source = False
    if music_on:
        music_overrides = dict(fallback["music_overrides"])
        music_overrides.update(_sanitize_music_overrides(parsed.get("music_overrides")))
        if "save_theme_name" in parsed:
            save_name = _clean_theme_name(parsed.get("save_theme_name"))
        else:
            save_name = fallback["save_theme_name"]
        if save_name:
            mode_raw = str(parsed.get("save_theme_mode") or fallback["save_theme_mode"] or "").strip().lower()
            save_mode = mode_raw if mode_raw in ("snapshot", "linked") else "snapshot"
        ignore_source = bool(parsed.get("ignore_current_source", fallback["ignore_current_source"]))
        if ignore_source:
            action = "none"

    return {
        "reply": reply,
        "action": action,
        "reset_filters": reset_filters,
        "search_queries": sanitized_q,
        "aesthetic_rubric": rubric,
        "subject_boosts": subject_boosts,
        "avoid_subjects": avoid_subjects,
        "ban_current": bool(parsed.get("ban_current", False)),
        "favorite_current": bool(parsed.get("favorite_current", False)) and not save_name,
        "provider": provider,
        "music_overrides": music_overrides,
        "save_theme_name": save_name,
        "save_theme_mode": save_mode,
        "ignore_current_source": ignore_source,
    }
