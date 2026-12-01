"""Theme query expansion, Discover synthesis, and taste profile distillation."""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from typing import Any

import aiohttp

from aura.config import AuraConfig

LOG = logging.getLogger(__name__)

_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "because", "been", "but", "by",
        "did", "do", "does", "for", "from", "had", "has", "have", "i", "in", "into",
        "is", "it", "its", "like", "liked", "dislike", "disliked", "love", "loved",
        "hate", "hated", "more", "most", "much", "my", "no", "not", "of", "on", "or",
        "really", "so", "some", "such", "than", "that", "the", "their", "them",
        "there", "these", "they", "this", "to", "too", "very", "was", "were",
        "what", "when", "where", "which", "who", "with", "would", "wallpaper",
        "wallpapers", "image", "photo", "picture", "looks", "look",
    }
)

_PHASE_QUERY_MODIFIERS = {
    "day": [
        "{base} bright daylight landscape",
        "{base} crisp morning photography",
        "{base} wide scenic view",
    ],
    "twilight": [
        "{base} golden hour sunset",
        "{base} twilight atmospheric",
        "{base} alpenglow moody light",
    ],
    "night": [
        "{base} night dark moody",
        "{base} starry night atmospheric",
        "{base} twilight midnight dark",
    ],
}


def extract_keywords(text: str, limit: int = 8) -> list[str]:
    """Extract clean lower-case descriptor tokens from user free-text."""
    tokens = re.findall(r"[a-zA-Z0-9]{3,}", text.lower())
    out: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        if tok in _STOPWORDS or tok in seen:
            continue
        seen.add(tok)
        out.append(tok)
        if len(out) >= limit:
            break
    return out


def build_deterministic_queries(
    prompt: str, taste_profile: dict[str, Any] | None = None
) -> dict[str, list[str]]:
    """Build concise phase-aware search queries suitable for strict-AND image APIs."""
    raw = re.sub(r"\s+", " ", prompt.strip()) or "alpine mountains"
    core_terms = extract_keywords(raw, limit=2)
    core = " ".join(core_terms) if core_terms else raw
    primary = core_terms[0] if core_terms else core

    taste = taste_profile or {}
    boost_tags = [str(t).strip() for t in (taste.get("boost_tags") or []) if str(t).strip()][:3]
    avoid_tags = [str(t).strip() for t in (taste.get("avoid_tags") or []) if str(t).strip()][:6]
    steering_notes = [str(n).strip() for n in (taste.get("steering_notes") or []) if str(n).strip()]

    steer_terms: list[str] = []
    if steering_notes:
        for tag in boost_tags:
            if tag not in core_terms and tag not in steer_terms:
                steer_terms.append(tag)
            if len(steer_terms) >= 2:
                break

    raw_phases: dict[str, list[str]] = {
        "day": [core, f"{core} landscape", f"{core} morning", f"{primary} nature"],
        "twilight": [f"{core} sunset", f"{core} dusk", f"{primary} sunset", core],
        "night": [f"{core} night", f"{core} dark", f"{primary} night", f"{primary} stars"],
    }
    if steer_terms:
        steered_pair = " ".join(steer_terms[:2])
        raw_phases["day"] = [f"{primary} {steered_pair}", f"{core} {steer_terms[0]}"] + raw_phases["day"]
        raw_phases["twilight"] = [f"{primary} {steer_terms[0]} sunset", f"{core} {steer_terms[0]}"] + raw_phases["twilight"]
        raw_phases["night"] = [f"{primary} {steer_terms[0]} night", f"{core} {steer_terms[0]}"] + raw_phases["night"]
    elif boost_tags:
        raw_phases["day"].append(f"{primary} {boost_tags[0]}")
        raw_phases["twilight"].append(f"{primary} {boost_tags[0]}")
        raw_phases["night"].append(f"{primary} {boost_tags[0]}")

    queries: dict[str, list[str]] = {
        "day": [],
        "twilight": [],
        "night": [],
        "negative": avoid_tags,
    }
    for phase_key, phase_list in raw_phases.items():
        deduped: list[str] = []
        seen: set[str] = set()
        for q in phase_list:
            qn = re.sub(r"\s+", " ", q).strip()
            if qn and qn.lower() not in seen:
                seen.add(qn.lower())
                deduped.append(qn)
        queries[phase_key] = deduped[:6]
    return queries


def build_discover_queries(
    favorites: list[dict[str, Any]],
    feedback_events: list[dict[str, Any]] | None = None,
    global_taste: dict[str, Any] | None = None,
) -> dict[str, list[str]]:
    """Synthesize fresh phase-aware discovery queries from favorited wallpapers & reasons."""
    if not favorites:
        return build_deterministic_queries(
            "atmospheric nature vista minimalist photography",
            global_taste,
        )

    keyword_weights: Counter[str] = Counter()
    for fav in favorites:
        weight = 1.0 + 0.8 * max(0, int(fav.get("upvotes") or 1) - 1)
        for tag in fav.get("tags") or []:
            for kw in extract_keywords(str(tag), limit=4):
                keyword_weights[kw] += weight
        title = str(fav.get("title") or "")
        for kw in extract_keywords(title, limit=5):
            keyword_weights[kw] += weight * 0.7

    for ev in feedback_events or []:
        vote = int(ev.get("vote") or 0)
        reason = str(ev.get("reason_text") or "")
        kws = extract_keywords(reason, limit=6)
        if vote > 0:
            for kw in kws:
                keyword_weights[kw] += 1.5
        elif vote < 0:
            for kw in kws:
                keyword_weights[kw] -= 1.2

    top_terms = [word for word, score in keyword_weights.most_common(12) if score > 0]
    if not top_terms:
        return build_deterministic_queries("scenic atmospheric photography", global_taste)

    # Combine top favorite concepts into distinct search seeds
    seeds: list[str] = []
    if len(top_terms) >= 2:
        seeds.append(f"{top_terms[0]} {top_terms[1]}")
    if len(top_terms) >= 4:
        seeds.append(f"{top_terms[2]} {top_terms[3]}")
    seeds.append(top_terms[0])

    merged: dict[str, list[str]] = {"day": [], "twilight": [], "night": [], "negative": []}
    avoid = [str(t) for t in ((global_taste or {}).get("avoid_tags") or [])][:6]
    merged["negative"] = avoid

    for seed in seeds:
        sub = build_deterministic_queries(seed, global_taste)
        for phase_key in ("day", "twilight", "night"):
            for q in sub[phase_key]:
                if q not in merged[phase_key]:
                    merged[phase_key].append(q)

    for phase_key in ("day", "twilight", "night"):
        merged[phase_key] = merged[phase_key][:8]
    return merged


_NEG_CLAUSE_RE = re.compile(
    r"^(?:no|not|avoid|without|less|never|exclude|skip)\b[:\s]*(.+)$",
    re.IGNORECASE,
)


def apply_steer_deterministic(
    existing_profile: dict[str, Any] | None, instruction: str
) -> dict[str, Any]:
    """Apply a user steering note onto a taste profile while preserving existing preferences."""
    cleaned = re.sub(r"\s+", " ", instruction.strip())[:140]
    profile = dict(existing_profile or {})
    notes = [str(n).strip() for n in (profile.get("steering_notes") or []) if str(n).strip()]
    likes = [str(x).strip() for x in (profile.get("likes") or []) if str(x).strip()]
    dislikes = [str(x).strip() for x in (profile.get("dislikes") or []) if str(x).strip()]
    boost_tags = [str(x).strip().lower() for x in (profile.get("boost_tags") or []) if str(x).strip()]
    avoid_tags = [str(x).strip().lower() for x in (profile.get("avoid_tags") or []) if str(x).strip()]

    if not cleaned:
        return {
            "likes": likes[:10],
            "dislikes": dislikes[:10],
            "boost_tags": boost_tags[:10],
            "avoid_tags": avoid_tags[:10],
            "steering_notes": notes[-6:],
        }

    notes = [n for n in notes if n.lower() != cleaned.lower()]
    notes.append(cleaned)
    notes = notes[-6:]

    pos_new: list[str] = []
    neg_new: list[str] = []
    clauses = [c.strip() for c in re.split(r"[,;.]+", cleaned) if c.strip()]
    for clause in clauses:
        neg_m = _NEG_CLAUSE_RE.match(clause)
        if neg_m:
            neg_phrase = neg_m.group(1).strip()
            if neg_phrase and neg_phrase not in dislikes:
                dislikes.insert(0, neg_phrase[:80])
            for kw in extract_keywords(neg_phrase, limit=6):
                if kw not in neg_new:
                    neg_new.append(kw)
        else:
            # Handle inline "X instead of Y" / "X not Y" / "X without Y"
            split_m = re.split(r"\b(?:no|not|without|avoid|instead of)\b", clause, maxsplit=1, flags=re.IGNORECASE)
            pos_part = split_m[0].strip()
            neg_part = split_m[1].strip() if len(split_m) > 1 else ""
            if pos_part and pos_part not in likes:
                likes.insert(0, pos_part[:80])
            for kw in extract_keywords(pos_part, limit=6):
                if kw not in pos_new:
                    pos_new.append(kw)
            if neg_part:
                if neg_part not in dislikes:
                    dislikes.insert(0, neg_part[:80])
                for kw in extract_keywords(neg_part, limit=6):
                    if kw not in neg_new:
                        neg_new.append(kw)

    # Prepend steered keywords while resolving conflicts cleanly
    merged_avoid = list(dict.fromkeys(neg_new + [t for t in avoid_tags if t not in pos_new]))[:10]
    merged_boost = list(
        dict.fromkeys(pos_new + [t for t in boost_tags if t not in merged_avoid])
    )[:10]

    return {
        "likes": likes[:10],
        "dislikes": dislikes[:10],
        "boost_tags": merged_boost,
        "avoid_tags": merged_avoid,
        "steering_notes": notes,
    }


def remove_steer_deterministic(
    existing_profile: dict[str, Any] | None, note: str = ""
) -> dict[str, Any]:
    """Remove a specific steering note (or clear all steering notes when note is empty)."""
    profile = dict(existing_profile or {})
    notes = [str(n).strip() for n in (profile.get("steering_notes") or []) if str(n).strip()]
    target = note.strip()
    if not target:
        notes = []
    else:
        notes = [n for n in notes if n != target]
    return {
        "likes": list(profile.get("likes") or [])[:10],
        "dislikes": list(profile.get("dislikes") or [])[:10],
        "boost_tags": list(profile.get("boost_tags") or [])[:10],
        "avoid_tags": list(profile.get("avoid_tags") or [])[:10],
        "steering_notes": notes,
    }


def distill_taste_profile_deterministic(
    existing_profile: dict[str, Any] | None,
    feedback_events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Update structured likes/dislikes/boost_tags/avoid_tags deterministically from feedback."""
    profile = dict(existing_profile or {})
    likes_counter: Counter[str] = Counter(profile.get("likes") or [])
    dislikes_counter: Counter[str] = Counter(profile.get("dislikes") or [])
    boost_counter: Counter[str] = Counter(profile.get("boost_tags") or [])
    avoid_counter: Counter[str] = Counter(profile.get("avoid_tags") or [])

    for ev in feedback_events:
        vote = int(ev.get("vote") or 0)
        reason = str(ev.get("reason_text") or "").strip()
        tags = [str(t).lower().strip() for t in (ev.get("tags") or []) if str(t).strip()]
        reason_kws = extract_keywords(reason, limit=6)

        if vote > 0:
            if reason:
                likes_counter[reason[:80]] += 1
            for kw in reason_kws:
                boost_counter[kw] += 2
            for tag in tags[:4]:
                if tag not in _STOPWORDS and len(tag) >= 3:
                    boost_counter[tag] += 1
        elif vote < 0:
            if reason:
                dislikes_counter[reason[:80]] += 1
            for kw in reason_kws:
                avoid_counter[kw] += 2
            for tag in tags[:4]:
                if tag not in _STOPWORDS and len(tag) >= 3:
                    avoid_counter[tag] += 1

    # Resolve conflicts cleanly (prefer avoid if strongly downvoted)
    boost_tags = [
        k for k, _ in boost_counter.most_common(12) if avoid_counter.get(k, 0) <= boost_counter[k]
    ][:10]
    avoid_tags = [
        k for k, _ in avoid_counter.most_common(12) if avoid_counter[k] > boost_counter.get(k, 0)
    ][:10]

    return {
        "likes": [k for k, _ in likes_counter.most_common(8)],
        "dislikes": [k for k, _ in dislikes_counter.most_common(8)],
        "boost_tags": boost_tags,
        "avoid_tags": avoid_tags,
        "steering_notes": list(profile.get("steering_notes") or [])[-6:],
    }


def _validate_queries_json(raw: Any, fallback: dict[str, list[str]]) -> dict[str, list[str]]:
    if not isinstance(raw, dict):
        return fallback
    out: dict[str, list[str]] = {}
    for key in ("day", "twilight", "night", "negative"):
        vals = raw.get(key)
        cleaned = (
            [str(v).strip() for v in vals if isinstance(v, str) and v.strip()][:8]
            if isinstance(vals, list)
            else []
        )
        out[key] = cleaned or list(fallback.get(key) or [])
    return out


async def expand_theme_queries_ollama(
    session: aiohttp.ClientSession,
    prompt: str,
    taste_profile: dict[str, Any] | None,
    config: AuraConfig,
    *,
    favorite_context: list[str] | None = None,
) -> dict[str, list[str]]:
    """Expand a theme prompt into solar-phase photographic queries via local Ollama with safe fallback."""
    fallback = build_deterministic_queries(prompt, taste_profile)
    if not config.ollama_enabled:
        return fallback

    fav_hint = f"\nFavorite wallpaper themes/tags: {', '.join(favorite_context[:10])}" if favorite_context else ""
    taste = taste_profile or {}
    steer_notes = [str(n).strip() for n in (taste.get("steering_notes") or []) if str(n).strip()]
    steer_hint = (
        f"\nActive user steering instructions (follow closely): {'; '.join(steer_notes)}"
        if steer_notes
        else ""
    )
    taste_json = json.dumps(taste, ensure_ascii=True)
    user_msg = (
        f"Generate wallpaper image search queries for desktop wallpapers matching: {prompt!r}."
        f"{fav_hint}{steer_hint}\nUser taste profile: {taste_json}\n"
        'Return strict JSON object with keys "day", "twilight", "night", "negative", '
        "each mapping to a list of 4 to 6 short photographic search query strings (2-4 words each)."
    )

    payload = {
        "model": config.ollama_model,
        "stream": False,
        "think": False,
        "format": "json",
        "keep_alive": config.ollama_keep_alive,
        "options": {"temperature": 0.35},
        "messages": [
            {
                "role": "system",
                "content": "You produce concise photographic search queries as valid JSON only.",
            },
            {"role": "user", "content": user_msg},
        ],
    }

    try:
        async with session.post(
            f"{config.ollama_url.rstrip('/')}/api/chat",
            json=payload,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            if resp.status != 200:
                return fallback
            body = await resp.json(content_type=None)
        content = ((body.get("message") or {}).get("content") or "").strip()
        if not content:
            return fallback
        parsed = json.loads(content)
        return _validate_queries_json(parsed, fallback)
    except Exception as exc:
        LOG.debug("Ollama query expansion fallback used (%s)", exc)
        return fallback


async def distill_taste_profile_ollama(
    session: aiohttp.ClientSession,
    existing_profile: dict[str, Any] | None,
    feedback_events: list[dict[str, Any]],
    config: AuraConfig,
) -> dict[str, Any]:
    """Refine taste profile via local Ollama when written feedback exists; falls back deterministically."""
    det = distill_taste_profile_deterministic(existing_profile, feedback_events)
    written = [ev for ev in feedback_events if str(ev.get("reason_text") or "").strip()]
    if not config.ollama_enabled or not written:
        return det

    snippets = [
        {
            "vote": "like" if int(ev.get("vote") or 0) > 0 else "dislike",
            "reason": str(ev.get("reason_text") or "")[:120],
            "title": str(ev.get("title") or "")[:60],
        }
        for ev in written[:15]
    ]
    payload = {
        "model": config.ollama_model,
        "stream": False,
        "think": False,
        "format": "json",
        "keep_alive": config.ollama_keep_alive,
        "options": {"temperature": 0.2},
        "messages": [
            {
                "role": "system",
                "content": (
                    "Distill wallpaper feedback into compact JSON with keys "
                    '"likes", "dislikes", "boost_tags", "avoid_tags" (arrays of short strings, max 8 each).'
                ),
            },
            {
                "role": "user",
                "content": json.dumps({"existing": det, "feedback": snippets}),
            },
        ],
    }
    try:
        async with session.post(
            f"{config.ollama_url.rstrip('/')}/api/chat",
            json=payload,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            if resp.status != 200:
                return det
            body = await resp.json(content_type=None)
        content = ((body.get("message") or {}).get("content") or "").strip()
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            return det
        out = dict(det)
        for key in ("likes", "dislikes", "boost_tags", "avoid_tags"):
            vals = parsed.get(key)
            if isinstance(vals, list) and vals:
                out[key] = [str(v).strip() for v in vals if str(v).strip()][:10]
        return out
    except Exception as exc:
        LOG.debug("Ollama taste distillation fallback used (%s)", exc)
        return det
