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
) -> dict[str, Any]:
    msg = user_message.strip()
    ban_current = bool(_BAN_RE.search(msg))
    fav_current = bool(_FAV_RE.search(msg)) and not ban_current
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
) -> dict[str, Any]:
    """Run one conversational wallpaper-curator turn, returning structured actions and sanitized queries."""
    theme_prompt = str(theme.get("prompt") or theme.get("name") or "alpine landscape")
    fallback = _deterministic_curator_fallback(
        user_message=user_message,
        theme_prompt=theme_prompt,
        taste=taste,
        queries=queries,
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
        "3. Put stylistic/compositional taste rules in aesthetic_rubric (used by vision vetting, not search APIs).\n"
        "4. Put tangible subjects to encourage/avoid in subject_boosts / avoid_subjects (do NOT trap queries with overly rigid negative filters when the user asks to broaden or reset).\n"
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
        timeout_s=24.0,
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

    return {
        "reply": reply,
        "action": action,
        "reset_filters": reset_filters,
        "search_queries": sanitized_q,
        "aesthetic_rubric": rubric,
        "subject_boosts": subject_boosts,
        "avoid_subjects": avoid_subjects,
        "ban_current": bool(parsed.get("ban_current", False)),
        "favorite_current": bool(parsed.get("favorite_current", False)),
        "provider": provider,
    }
