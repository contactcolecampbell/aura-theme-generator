"""Overnight reflection & taste hygiene for Aura themes."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from aura.db import AuraDB
from aura.llm import LLMClient

LOG = logging.getLogger(__name__)

# Global avoid entries containing these time-of-day or broad genre words break themes across light/subject shifts.
_TOXIC_GLOBAL_AVOID_WORDS = {
    "night",
    "nighttime",
    "dark",
    "darkness",
    "day",
    "daytime",
    "daylight",
    "light",
    "sunlight",
    "sunny",
    "moonlight",
    "dawn",
    "dusk",
    "sunrise",
    "sunset",
    "twilight",
    "morning",
    "evening",
    "midnight",
    "bright",
    "landscape",
    "landscapes",
    "city",
    "cities",
    "cityscape",
    "cityscapes",
    "scenery",
    "nature",
    "street",
    "streets",
    "mountain",
    "mountains",
    "forest",
    "ocean",
    "sea",
    "sky",
    "architecture",
    "building",
    "buildings",
    "wallpaper",
    "wallpapers",
    "photo",
    "photos",
    "photography",
    "ai",
    "ai_generated",
    "general",
    "out",
    "place",
    "current",
    "weird",
    "review",
    "obviously",
    "another",
    "cool",
}

_JUNK_BOOST_WORDS = {
    "ai_generated",
    "review",
    "cool",
    "photos",
    "obviously",
    "another",
    "great",
    "many",
    "real",
    "out",
    "place",
    "current",
    "weird",
}

_TASTE_LIST_CAPS: dict[str, int] = {
    "likes": 12,
    "dislikes": 12,
    "subject_boosts": 12,
    "avoid_subjects": 12,
    "aesthetic_rubric": 8,
    "prompt_rules": 8,
}

_SYSTEM = (
    "You are Aura's senior art director performing an overnight post-mortem on one wallpaper theme.\n"
    "Review the theme brief (`theme_prompt`), description, search `queries`, `taste_profile`, "
    "global taste, recent user chat messages, and recent feedback joined with AI generation prompts (`gen_prompt`).\n"
    "\n"
    "Your goals:\n"
    "1. HEAL DRIFT IN theme_prompt: keep `theme_prompt` as a clean, broad aesthetic brief matching "
    "what the user actually wants (for example `cyberpunk landscapes` or `cyberpunk landscapes with "
    "varied futuristic architecture`). NEVER keep one-off render/defect fixes inside `theme_prompt` "
    "(e.g. `connected monorails`, `no broken rails`, `attached wheels`, `photorealistic`).\n"
    "2. PROMOTE DEFECT LESSONS TO prompt_rules AND aesthetic_rubric:\n"
    "   - Put concrete scene-writing instructions for the prompt director into `prompt_rules` "
    "(e.g. rail vehicles cleanly bogied on continuous rails with overhead wires; cable trams show "
    "visible hauling cables and pylons; match engineering to environment—never put ship hulls on "
    "land cliffs; avoid CGI/plastic descriptors).\n"
    "   - Put visual QA rejection criteria into `aesthetic_rubric` (so bad renders are caught).\n"
    "   - Do NOT put overly literal subject bans in `avoid_subjects` just because one render glitched.\n"
    "3. RESPECT USER INTENT: preserve lasting aesthetic direction (e.g. less brutalism, more varied "
    "architecture); never alter or ask to clear `steering_notes` (code keeps it verbatim).\n"
    "4. CLEAN QUERIES & GLOBAL TASTE: only update `queries` (dict with keys `day`, `twilight`, `night`, "
    "`negative`) if existing queries are polluted by one-off defect terms. `global_taste` is applied to "
    "EVERY theme, so list in `global_remove` (copied exactly, up to 8) the global entries from any of its "
    "lists that belong to one theme's subject or place (e.g. `tokyo`, `neon lighting`, `narrow alleys`, "
    "`cyberpunk aesthetic`), contradict this theme, or are overly broad or time-of-day words. Keep real "
    "cross-theme taste (photorealism, no robots, no clutter).\n"
    "5. DESCRIPTION: only set `description` if `can_update_description` is true AND it needs cleanup "
    "(<= 200 chars, plain 1-2 sentences, no 'this theme' or hype); otherwise set null.\n"
    "\n"
    "Return strict JSON only:\n"
    "{\n"
    '  "summary": "1-2 sentences summarizing findings and changes",\n'
    '  "theme_prompt": null or "cleaned theme brief",\n'
    '  "description": null or "cleaned description <= 200 chars",\n'
    '  "queries": null or {"day": [...], "twilight": [...], "night": [...], "negative": [...]},\n'
    '  "taste_updates": {\n'
    '    "likes": [...],\n'
    '    "dislikes": [...],\n'
    '    "subject_boosts": [...],\n'
    '    "avoid_subjects": [...],\n'
    '    "aesthetic_rubric": [...],\n'
    '    "prompt_rules": [...]\n'
    "  },\n"
    '  "global_remove": [...]\n'
    "}"
)


@dataclass(slots=True)
class ReflectionResult:
    """Summary of one post-mortem reflection pass for a theme."""

    theme_id: int
    theme_slug: str
    theme_name: str
    provider: str
    summary: str
    updated_prompt: bool = False
    updated_description: bool = False
    updated_taste: bool = False
    updated_queries: bool = False
    sanitized_global_taste: bool = False
    prompt_before: str = ""
    prompt_after: str = ""
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize reflection outcome for CLI/HTTP/D-Bus responses."""
        return {
            "theme_id": self.theme_id,
            "theme_slug": self.theme_slug,
            "theme_name": self.theme_name,
            "provider": self.provider,
            "summary": self.summary,
            "updated_prompt": self.updated_prompt,
            "updated_description": self.updated_description,
            "updated_taste": self.updated_taste,
            "updated_queries": self.updated_queries,
            "sanitized_global_taste": self.sanitized_global_taste,
            "prompt_before": self.prompt_before,
            "prompt_after": self.prompt_after,
            "notes": list(self.notes),
        }


def _clean_str_list(items: Any, *, limit: int = 12) -> list[str]:
    if not isinstance(items, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        s = " ".join(str(raw or "").split()).strip()
        if not s:
            continue
        key = s.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(s[:180])
        if len(out) >= limit:
            break
    return out


def _decode_json_field(val: Any, default: Any) -> Any:
    if isinstance(val, type(default)):
        return val
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            if isinstance(parsed, type(default)):
                return parsed
        except Exception:
            pass
    return default


def _theme_words(theme_prompts: list[str] | None) -> set[str]:
    words: set[str] = set()
    for prompt in theme_prompts or ():
        for tok in re.findall(r"[a-z]{3,}", str(prompt or "").lower()):
            words.add(tok)
    return words


def _filter_blocked_tags(items: Any, *, blocked: set[str], limit: int = 20) -> list[str]:
    kept: list[str] = []
    for entry in _clean_str_list(items, limit=limit):
        low = entry.lower()
        if low in blocked:
            continue
        tokens = re.findall(r"[a-z0-9_]+", low)
        if tokens and all(tok in blocked for tok in tokens):
            continue
        kept.append(entry)
    return kept


def sanitize_global_taste(
    profile: dict[str, Any] | None,
    *,
    theme_prompts: list[str] | None = None,
    extra_remove: list[str] | None = None,
) -> dict[str, Any]:
    """Strip time-of-day and core-theme poison tags from global taste while preserving real tastes.

    `extra_remove` entries (exact, case-insensitive) are dropped from every list, since the scene writer
    applies global taste to every theme.
    """
    src = dict(profile) if isinstance(profile, dict) else {}
    blocked = set(_TOXIC_GLOBAL_AVOID_WORDS) | _theme_words(theme_prompts)
    extra_exact = {str(x or "").strip().lower() for x in (extra_remove or []) if str(x or "").strip()}
    avoid_blocked = blocked | extra_exact

    for avoid_key in ("avoid_tags", "avoid_subjects"):
        if avoid_key in src:
            src[avoid_key] = _filter_blocked_tags(src.get(avoid_key), blocked=avoid_blocked, limit=20)

    if "boost_tags" in src:
        src["boost_tags"] = _filter_blocked_tags(
            src.get("boost_tags"), blocked=set(_JUNK_BOOST_WORDS) | extra_exact, limit=20
        )

    for key in ("likes", "dislikes", "subject_boosts", "aesthetic_rubric", "prompt_rules"):
        if key in src:
            src[key] = [
                entry
                for entry in _clean_str_list(src.get(key), limit=_TASTE_LIST_CAPS.get(key, 12))
                if entry.lower() not in extra_exact
            ]

    return src


def _sanitize_queries(
    proposed: Any, current: Any, *, theme_prompt: str = ""
) -> dict[str, list[str]] | None:
    blocked_neg = set(_TOXIC_GLOBAL_AVOID_WORDS) | _theme_words([theme_prompt])
    base = dict(current) if isinstance(current, dict) else {}
    if not isinstance(proposed, dict):
        if not base or not isinstance(base.get("negative"), (list, tuple)):
            return None
        cleaned_neg = _filter_blocked_tags(base.get("negative"), blocked=blocked_neg, limit=10)
        if cleaned_neg == list(base.get("negative") or []):
            return None
        out_base = {k: list(v) if isinstance(v, (list, tuple)) else v for k, v in base.items()}
        out_base["negative"] = cleaned_neg
        return out_base if (out_base.get("day") or out_base.get("night") or out_base.get("twilight")) else None

    valid_keys = {"day", "twilight", "night", "negative"} | set(base.keys())
    out: dict[str, list[str]] = {}
    for k in ("day", "twilight", "night", "negative"):
        if k in proposed and isinstance(proposed[k], (list, tuple)):
            limit = 10 if k == "negative" else 8
            vals = (
                _filter_blocked_tags(proposed[k], blocked=blocked_neg, limit=limit)
                if k == "negative"
                else _clean_str_list(proposed[k], limit=limit)
            )
            out[k] = vals
        elif k in base and isinstance(base[k], (list, tuple)):
            limit = 10 if k == "negative" else 8
            vals = (
                _filter_blocked_tags(base[k], blocked=blocked_neg, limit=limit)
                if k == "negative"
                else _clean_str_list(base[k], limit=limit)
            )
            out[k] = vals
    for k, v in proposed.items():
        sk = str(k or "").strip()
        if sk not in out and sk in valid_keys and isinstance(v, (list, tuple)):
            out[sk] = _clean_str_list(v, limit=8)
    return out if (out.get("day") or out.get("night") or out.get("twilight")) else None


async def run_reflection(
    db: AuraDB,
    llm: LLMClient,
    session: aiohttp.ClientSession,
    theme: dict[str, Any],
    *,
    ollama_model: str = "gemma4:26b",
    feedback_limit: int = 24,
    chat_limit: int = 30,
    timeout_s: float = 90.0,
) -> ReflectionResult | None:
    """Run a holistic post-mortem reflection pass for a single theme and persist cleaned guidance."""
    theme_id = int(theme["id"])
    theme_slug = str(theme.get("slug") or "")
    theme_name = str(theme.get("name") or "")
    prompt_before = " ".join(str(theme.get("prompt") or "").split()).strip()
    desc_before = str(theme.get("description") or "").strip()
    desc_source = str(theme.get("description_source") or "auto").strip().lower()
    can_update_description = desc_source != "user"

    current_taste = dict(_decode_json_field(theme.get("taste_profile") or theme.get("taste_profile_json"), {}))
    current_queries = dict(_decode_json_field(theme.get("queries") or theme.get("queries_json"), {}))
    chat_rows = db.get_chat_messages(theme_id, limit=chat_limit)
    feedback_rows = db.get_recent_feedback_with_prompts(theme_id, limit=feedback_limit)

    all_theme_prompts = [prompt_before]
    try:
        all_theme_prompts.extend(
            str(t.get("prompt") or "") for t in db.list_themes() if str(t.get("prompt") or "").strip()
        )
    except Exception:
        pass

    raw_global = db.get_global_taste()
    precleaned_global = sanitize_global_taste(raw_global, theme_prompts=all_theme_prompts)

    chat_context = [
        {
            "role": str(m.get("role") or ""),
            "text": str(m.get("text") or "")[:400],
            "action": str(m.get("action") or ""),
            "created_at": str(m.get("created_at") or ""),
        }
        for m in chat_rows[-chat_limit:]
    ]
    feedback_context = [
        {
            "vote": int(f.get("vote") or 0),
            "reason": str(f.get("reason_text") or "")[:240],
            "solar_phase": str(f.get("solar_phase") or ""),
            "scope": str(f.get("scope") or "theme"),
            "source": str(f.get("source") or ""),
            "title": str(f.get("title") or "")[:80],
            "gen_prompt": str(f.get("gen_prompt") or "")[:450],
            "created_at": str(f.get("created_at") or ""),
        }
        for f in feedback_rows
    ]

    user_payload = {
        "theme_name": theme_name,
        "theme_slug": theme_slug,
        "theme_prompt": prompt_before,
        "description": desc_before,
        "can_update_description": can_update_description,
        "queries": current_queries,
        "taste_profile": current_taste,
        "global_taste": precleaned_global,
        "recent_chat": chat_context,
        "recent_feedback": feedback_context,
    }

    parsed, provider = await llm.chat_json(
        session,
        system_prompt=_SYSTEM,
        messages=[{"role": "user", "content": json.dumps(user_payload, ensure_ascii=True)}],
        temperature=0.25,
        timeout_s=timeout_s,
        keep_alive="0s",
        thinking="medium",
        ollama_model_override=ollama_model,
    )
    if not isinstance(parsed, dict):
        LOG.warning("Reflection LLM returned no usable JSON for theme %s", theme_slug or theme_id)
        return None

    summary = " ".join(str(parsed.get("summary") or "").split()).strip() or "Reflection completed."
    result = ReflectionResult(
        theme_id=theme_id,
        theme_slug=theme_slug,
        theme_name=theme_name,
        provider=provider,
        summary=summary[:300],
        prompt_before=prompt_before,
        prompt_after=prompt_before,
    )

    new_prompt_raw = parsed.get("theme_prompt")
    if isinstance(new_prompt_raw, str):
        new_prompt = " ".join(new_prompt_raw.split()).strip()[:140]
        if new_prompt and new_prompt != prompt_before:
            db.set_theme_prompt(theme_id, new_prompt)
            result.updated_prompt = True
            result.prompt_after = new_prompt
            result.notes.append(f"prompt: {prompt_before!r} -> {new_prompt!r}")

    if can_update_description and isinstance(parsed.get("description"), str):
        new_desc = " ".join(str(parsed["description"]).split()).strip()[:200]
        if new_desc and new_desc != desc_before:
            db.set_theme_description(theme_id, new_desc, source="ai")
            result.updated_description = True
            result.notes.append("updated description")

    final_theme_prompt = result.prompt_after or prompt_before
    new_queries = _sanitize_queries(
        parsed.get("queries"), current_queries, theme_prompt=final_theme_prompt
    )
    if new_queries is not None and new_queries != current_queries:
        db.update_theme_queries(theme_id, new_queries)
        result.updated_queries = True
        result.notes.append("updated queries")

    taste_updates = parsed.get("taste_updates")
    merged_taste = dict(current_taste)
    taste_changed = False
    if isinstance(taste_updates, dict):
        for key, cap in _TASTE_LIST_CAPS.items():
            if key not in taste_updates:
                continue
            val = taste_updates.get(key)
            if not isinstance(val, (list, tuple)):
                continue
            cleaned_list = _clean_str_list(val, limit=cap)
            if cleaned_list != _clean_str_list(merged_taste.get(key), limit=cap):
                merged_taste[key] = cleaned_list
                taste_changed = True

    theme_avoid_blocked = set(_TOXIC_GLOBAL_AVOID_WORDS) | _theme_words([final_theme_prompt])
    for avoid_key in ("avoid_tags", "avoid_subjects"):
        if avoid_key in merged_taste:
            filtered = _filter_blocked_tags(
                merged_taste.get(avoid_key), blocked=theme_avoid_blocked, limit=20
            )
            if filtered != list(merged_taste.get(avoid_key) or []):
                merged_taste[avoid_key] = filtered
                taste_changed = True
    if "boost_tags" in merged_taste:
        filtered_boosts = _filter_blocked_tags(
            merged_taste.get("boost_tags"), blocked=set(_JUNK_BOOST_WORDS), limit=20
        )
        if filtered_boosts != list(merged_taste.get("boost_tags") or []):
            merged_taste["boost_tags"] = filtered_boosts
            taste_changed = True

    # Preserve the user's explicit chat steering notes verbatim.
    if "steering_notes" in current_taste:
        merged_taste["steering_notes"] = current_taste["steering_notes"]
    if taste_changed:
        db.update_theme_taste(theme_id, merged_taste)
        result.updated_taste = True
        result.notes.append("updated taste profile / prompt rules")

    # `global_avoid_remove` is the key older prompts asked for.
    extra_remove = _clean_str_list(
        parsed.get("global_remove") or parsed.get("global_avoid_remove"), limit=8
    )
    final_prompts = list(all_theme_prompts)
    if result.prompt_after:
        final_prompts.append(result.prompt_after)
    cleaned_global = sanitize_global_taste(
        raw_global, theme_prompts=final_prompts, extra_remove=extra_remove
    )
    if cleaned_global != raw_global:
        db.set_global_taste(cleaned_global)
        result.sanitized_global_taste = True
        removed = sorted(
            {
                str(entry)
                for key, vals in raw_global.items()
                if isinstance(vals, list)
                for entry in vals
                if str(entry) not in {str(v) for v in (cleaned_global.get(key) or [])}
            }
        )
        result.notes.append(
            "sanitized global taste" + (f" (removed: {', '.join(removed)})" if removed else "")
        )

    return result
