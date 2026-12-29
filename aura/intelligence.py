"""Theme query expansion, Discover synthesis, and taste profile distillation."""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from collections.abc import Iterable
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

_META_QUERY_WORDS = frozenset(
    {
        "nice", "good", "great", "cool", "bad", "worse", "worst",
        "scene", "scenes", "emotion", "emotions", "emotional",
        "feeling", "feelings", "vibe", "vibes", "aesthetic", "aesthetics",
        "theme", "themes", "subject", "subjects",
        "background", "backgrounds", "photograph", "photographs", "photography",
        "photos", "images", "pictures", "shot", "shots", "pic", "pics",
        "style", "styles", "styled", "looking", "technical", "crisp",
        "clean", "modern", "fresh", "variety", "diverse", "different",
        "better", "best", "show", "reset", "narrow", "filter", "filters",
        "want", "give", "make", "find", "pick", "picks", "suggest",
        "suggestion", "suggestions", "option", "options", "quality",
        "resolution", "high", "uhd", "hdr", "4k", "please", "thanks",
        "mood", "scenic", "view",
    }
)

_PHASE_QUERY_MODIFIERS = {
    "day": [
        "{base} daylight landscape",
        "{base} bright morning",
        "{base} sunlight wide",
    ],
    "twilight": [
        "{base} golden hour sunset",
        "{base} twilight horizon",
        "{base} alpenglow dusk",
    ],
    "night": [
        "{base} night dark",
        "{base} starry night",
        "{base} moonlight night",
    ],
}


def sanitize_search_query(query: str, max_words: int = 4) -> str:
    """Keep only concrete visual/subject terms so meta words never poison image search APIs."""
    raw_tokens = re.findall(r"[a-zA-Z0-9][a-zA-Z0-9'-]*", str(query or ""))
    out: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        low = tok.lower().strip("'-")
        if not low or len(low) < 2:
            continue
        if low in _STOPWORDS or low in _META_QUERY_WORDS or low in seen:
            continue
        seen.add(low)
        out.append(tok)
        if len(out) >= max_words:
            break
    return " ".join(out)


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
    clean_base = sanitize_search_query(raw, max_words=3)
    core_terms = extract_keywords(clean_base or raw, limit=2)
    core_terms = [t for t in core_terms if t.lower() not in _META_QUERY_WORDS]
    core = " ".join(core_terms) if core_terms else (clean_base or "alpine mountains")
    primary = core_terms[0] if core_terms else core.split()[0]

    taste = taste_profile or {}
    raw_subject_boosts = [
        str(t).strip()
        for t in (taste.get("subject_boosts") or [])
        if str(t).strip() and str(t).strip().lower() not in _META_QUERY_WORDS
    ]
    raw_boost_tags = [
        str(t).strip()
        for t in (taste.get("boost_tags") or [])
        if str(t).strip() and str(t).strip().lower() not in _META_QUERY_WORDS
    ]
    boost_tags = list(dict.fromkeys(raw_subject_boosts + raw_boost_tags))[:4]
    avoid_subjects = [str(t).strip() for t in (taste.get("avoid_subjects") or []) if str(t).strip()]
    avoid_tags = [str(t).strip() for t in (taste.get("avoid_tags") or []) if str(t).strip()]
    merged_negative = list(dict.fromkeys(avoid_subjects + avoid_tags))[:8]
    steering_notes = [str(n).strip() for n in (taste.get("steering_notes") or []) if str(n).strip()]

    steer_terms: list[str] = []
    if steering_notes or raw_subject_boosts:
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
        raw_phases["twilight"] = [f"{primary} {steered_pair} sunset", f"{core} {steer_terms[0]}"] + raw_phases["twilight"]
        raw_phases["night"] = [f"{primary} {steered_pair} night", f"{core} {steer_terms[0]}"] + raw_phases["night"]
    elif boost_tags:
        raw_phases["day"].append(f"{primary} {boost_tags[0]}")
        raw_phases["twilight"].append(f"{primary} {boost_tags[0]}")
        raw_phases["night"].append(f"{primary} {boost_tags[0]}")

    queries: dict[str, list[str]] = {
        "day": [],
        "twilight": [],
        "night": [],
        "negative": merged_negative,
    }
    for phase_key, phase_list in raw_phases.items():
        deduped: list[str] = []
        seen: set[str] = set()
        for q in phase_list:
            qn = sanitize_search_query(q, max_words=4)
            if qn and qn.lower() not in seen:
                seen.add(qn.lower())
                deduped.append(qn)
        queries[phase_key] = deduped[:6] or [core]
    return queries


def build_broader_queries(
    prompt: str, phase_suffix: str = "", tried: Iterable[str] = ()
) -> list[str]:
    """Single-subject queries for when a theme's own queries find too few photos.

    The free photo sources match every word, so "alpine mountains night" can return one photo where
    "mountains night" returns dozens. The last word comes first: in a two-word theme it is usually
    the subject ("alpine mountains", "misty forests"). Queries already tried are left out, so a
    one-word theme has nothing broader to offer.
    """
    clean = sanitize_search_query(prompt, max_words=3)
    terms = [t for t in extract_keywords(clean, limit=3) if t not in _META_QUERY_WORDS]
    done = {str(q).strip().lower() for q in tried}
    out: list[str] = []
    for term in reversed(terms):
        query = f"{term} {phase_suffix}".strip()
        if query.lower() not in done and query not in out:
            out.append(query)
    return out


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
    """Apply a user steering note onto a taste profile while separating subjects from aesthetics."""
    cleaned = re.sub(r"\s+", " ", instruction.strip())[:140]
    profile = dict(existing_profile or {})
    notes = [str(n).strip() for n in (profile.get("steering_notes") or []) if str(n).strip()]
    likes = [str(x).strip() for x in (profile.get("likes") or []) if str(x).strip()]
    dislikes = [str(x).strip() for x in (profile.get("dislikes") or []) if str(x).strip()]
    boost_tags = [str(x).strip().lower() for x in (profile.get("boost_tags") or []) if str(x).strip()]
    avoid_tags = [str(x).strip().lower() for x in (profile.get("avoid_tags") or []) if str(x).strip()]
    rubric = [str(x).strip() for x in (profile.get("aesthetic_rubric") or []) if str(x).strip()]
    subject_boosts = [str(x).strip().lower() for x in (profile.get("subject_boosts") or []) if str(x).strip()]
    avoid_subjects = [str(x).strip().lower() for x in (profile.get("avoid_subjects") or []) if str(x).strip()]

    if not cleaned:
        return {
            "likes": likes[:10],
            "dislikes": dislikes[:10],
            "boost_tags": boost_tags[:10],
            "avoid_tags": avoid_tags[:10],
            "aesthetic_rubric": rubric[:10],
            "subject_boosts": subject_boosts[:10],
            "avoid_subjects": avoid_subjects[:10],
            "steering_notes": notes[-6:],
        }

    notes = [n for n in notes if n.lower() != cleaned.lower()]
    notes.append(cleaned)
    notes = notes[-6:]

    pos_new: list[str] = []
    pos_subjects: list[str] = []
    neg_new: list[str] = []
    rubric_new: list[str] = []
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
            if pos_part:
                if pos_part not in likes:
                    likes.insert(0, pos_part[:80])
                if any(w in _META_QUERY_WORDS for w in re.findall(r"[a-z]+", pos_part.lower())):
                    if pos_part[:80] not in rubric_new:
                        rubric_new.append(pos_part[:80])
            for kw in extract_keywords(pos_part, limit=6):
                if kw not in pos_new:
                    pos_new.append(kw)
                if kw not in _META_QUERY_WORDS and kw not in pos_subjects:
                    pos_subjects.append(kw)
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
    merged_avoid_subjects = list(
        dict.fromkeys(neg_new + [t for t in avoid_subjects if t not in pos_subjects])
    )[:10]
    merged_subject_boosts = list(
        dict.fromkeys(pos_subjects + [t for t in subject_boosts if t not in merged_avoid_subjects])
    )[:10]
    merged_rubric = list(dict.fromkeys(rubric_new + rubric))[:10]

    return {
        "likes": likes[:10],
        "dislikes": dislikes[:10],
        "boost_tags": merged_boost,
        "avoid_tags": merged_avoid,
        "aesthetic_rubric": merged_rubric,
        "subject_boosts": merged_subject_boosts,
        "avoid_subjects": merged_avoid_subjects,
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
        "aesthetic_rubric": list(profile.get("aesthetic_rubric") or [])[:10],
        "subject_boosts": list(profile.get("subject_boosts") or [])[:10],
        "avoid_subjects": list(profile.get("avoid_subjects") or [])[:10],
        "steering_notes": notes,
    }


_INSTEAD_RE = re.compile(r"\s*,?\s*\b(?:instead of|rather than)\b\s*", re.IGNORECASE)
_WISH_RE = re.compile(
    r"^\s*(?:please\s+)?(?:focus(?:\s+more)?\s+on|more(?:\s+of)?|prefer|i\s+(?:want|prefer)|"
    r"show\s+me|go\s+for)\b\s*",
    re.IGNORECASE,
)
_UNWISH_RE = re.compile(
    r"^\s*(?:please\s+)?(?:less|fewer|no\s+more|avoid|stop\s+showing|don'?t\s+show)\b\s*",
    re.IGNORECASE,
)


def note_wishes(reason: str, vote: int) -> list[tuple[str, int]]:
    """Split a "Why?" note into (text, +1 wanted / -1 unwanted) parts.

    A note says what the user wants whatever the vote: "focus more on tight alleys instead of
    wide panoramas" on a Never show wants tight alleys and not wide panoramas. A plain note
    ("too cluttered") follows the vote.
    """
    text = " ".join(str(reason or "").split())
    if not text:
        return []
    parts = _INSTEAD_RE.split(text, maxsplit=1)
    if len(parts) == 2 and parts[0].strip(" ,.") and parts[1].strip(" ,."):
        wanted = _WISH_RE.sub("", parts[0]).strip(" ,.")
        return [(wanted or parts[0].strip(" ,."), 1), (parts[1].strip(" ,."), -1)]
    if _WISH_RE.match(text) and _WISH_RE.sub("", text).strip(" ,."):
        return [(_WISH_RE.sub("", text).strip(" ,."), 1)]
    if _UNWISH_RE.match(text) and _UNWISH_RE.sub("", text).strip(" ,."):
        return [(_UNWISH_RE.sub("", text).strip(" ,."), -1)]
    return [(text, 1 if vote > 0 else -1)]


def distill_taste_profile_deterministic(
    existing_profile: dict[str, Any] | None,
    feedback_events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Update structured taste fields deterministically from feedback events."""
    profile = dict(existing_profile or {})
    likes_counter: Counter[str] = Counter(profile.get("likes") or [])
    dislikes_counter: Counter[str] = Counter(profile.get("dislikes") or [])
    boost_counter: Counter[str] = Counter(profile.get("boost_tags") or [])
    avoid_counter: Counter[str] = Counter(profile.get("avoid_tags") or [])

    for ev in feedback_events:
        vote = int(ev.get("vote") or 0)
        reason = str(ev.get("reason_text") or "").strip()
        tags = [str(t).lower().strip() for t in (ev.get("tags") or []) if str(t).strip()]

        for part, wanted in note_wishes(reason, vote) if vote else []:
            kws = extract_keywords(part, limit=6)
            if wanted > 0:
                likes_counter[part[:80]] += 1
                for kw in kws:
                    boost_counter[kw] += 2
            else:
                dislikes_counter[part[:80]] += 1
                for kw in kws:
                    avoid_counter[kw] += 2
        tag_counter = boost_counter if vote > 0 else avoid_counter if vote < 0 else None
        if tag_counter is not None:
            for tag in tags[:4]:
                if tag not in _STOPWORDS and len(tag) >= 3:
                    tag_counter[tag] += 1

    # Resolve conflicts cleanly (prefer avoid if strongly downvoted)
    boost_tags = [
        k for k, _ in boost_counter.most_common(12) if avoid_counter.get(k, 0) <= boost_counter[k]
    ][:10]
    avoid_tags = [
        k for k, _ in avoid_counter.most_common(12) if avoid_counter[k] > boost_counter.get(k, 0)
    ][:10]
    subject_boosts = [
        t for t in list(profile.get("subject_boosts") or boost_tags)
        if t.lower() not in _META_QUERY_WORDS and t not in avoid_tags
    ][:10]
    avoid_subjects = [
        t for t in list(profile.get("avoid_subjects") or avoid_tags)
        if t not in subject_boosts
    ][:10]

    return {
        "likes": [k for k, _ in likes_counter.most_common(8)],
        "dislikes": [k for k, _ in dislikes_counter.most_common(8)],
        "boost_tags": boost_tags,
        "avoid_tags": avoid_tags,
        "aesthetic_rubric": list(profile.get("aesthetic_rubric") or [])[:10],
        "subject_boosts": subject_boosts,
        "avoid_subjects": avoid_subjects,
        "steering_notes": list(profile.get("steering_notes") or [])[-6:],
    }


def _validate_queries_json(raw: Any, fallback: dict[str, list[str]]) -> dict[str, list[str]]:
    if not isinstance(raw, dict):
        return fallback
    out: dict[str, list[str]] = {}
    for key in ("day", "twilight", "night", "negative"):
        vals = raw.get(key)
        raw_strs = (
            [str(v).strip() for v in vals if isinstance(v, str) and v.strip()][:8]
            if isinstance(vals, list)
            else []
        )
        if key == "negative":
            cleaned = [s for s in raw_strs if s]
        else:
            cleaned = []
            seen_q: set[str] = set()
            for q in raw_strs:
                sq = sanitize_search_query(q, max_words=4)
                if sq and sq.lower() not in seen_q:
                    seen_q.add(sq.lower())
                    cleaned.append(sq)
        out[key] = cleaned or list(fallback.get(key) or [])
    return out


async def expand_theme_queries_ollama(
    session: aiohttp.ClientSession,
    prompt: str,
    taste_profile: dict[str, Any] | None,
    config: AuraConfig,
    *,
    favorite_context: list[str] | None = None,
    llm: Any | None = None,
) -> dict[str, list[str]]:
    """Expand a theme prompt into solar-phase photographic queries via configured LLM or local Ollama."""
    fallback = build_deterministic_queries(prompt, taste_profile)

    fav_hint = f"\nFavorite wallpaper themes/tags: {', '.join(favorite_context[:10])}" if favorite_context else ""
    taste = taste_profile or {}
    steer_notes = [str(n).strip() for n in (taste.get("steering_notes") or []) if str(n).strip()]
    rubric = [str(r).strip() for r in (taste.get("aesthetic_rubric") or []) if str(r).strip()]
    subject_boosts = [str(s).strip() for s in (taste.get("subject_boosts") or []) if str(s).strip()]
    avoid_subjects = [str(a).strip() for a in (taste.get("avoid_subjects") or []) if str(a).strip()]
    steer_hint = (
        f"\nActive user steering instructions (follow closely): {'; '.join(steer_notes)}"
        if steer_notes
        else ""
    )
    rubric_hint = (
        f"\nAesthetic rubric (visual mood/style guidance ONLY — never put adjectives like nice/emotions/modern into search queries): {'; '.join(rubric)}"
        if rubric
        else ""
    )
    boost_hint = f"\nPreferred concrete subjects: {', '.join(subject_boosts)}" if subject_boosts else ""
    avoid_hint = f"\nAvoid concrete subjects: {', '.join(avoid_subjects)}" if avoid_subjects else ""
    taste_json = json.dumps(taste, ensure_ascii=True)
    system_prompt = (
        "You produce concise photographic image search queries as valid JSON only. "
        "Every query in day/twilight/night MUST contain 2 to 4 concrete visual subject and lighting words "
        "(e.g. 'backcountry skiing powder', 'snowy alpine chalet dusk'). "
        "NEVER include meta/feedback words such as nice, scene, emotions, modern, clean, crisp, mood, shot, photo, or wallpaper."
    )
    user_msg = (
        f"Generate wallpaper image search queries for desktop wallpapers matching: {prompt!r}."
        f"{fav_hint}{steer_hint}{rubric_hint}{boost_hint}{avoid_hint}\nUser taste profile: {taste_json}\n"
        'Return strict JSON object with keys "day", "twilight", "night", "negative", '
        "each mapping to a list of 4 to 6 short photographic search query strings (2-4 concrete words each)."
    )

    if llm is not None and llm.resolve_backend()[0] != "none":
        try:
            parsed, _provider = await llm.chat_json(
                session,
                system_prompt=system_prompt,
                messages=[{"role": "user", "content": user_msg}],
                temperature=0.35,
                timeout_s=20.0,
            )
            if parsed is not None:
                return _validate_queries_json(parsed, fallback)
        except Exception as exc:
            LOG.debug("LLM query expansion fallback used (%s)", exc)
        return fallback

    if not config.ollama_enabled:
        return fallback

    payload = {
        "model": config.ollama_model,
        "stream": False,
        "think": False,
        "format": "json",
        "keep_alive": config.ollama_keep_alive,
        "options": {"temperature": 0.35},
        "messages": [
            {"role": "system", "content": system_prompt},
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
    *,
    llm: Any | None = None,
) -> dict[str, Any]:
    """Refine taste profile via configured LLM when written feedback exists; falls back deterministically."""
    det = distill_taste_profile_deterministic(existing_profile, feedback_events)
    written = [ev for ev in feedback_events if str(ev.get("reason_text") or "").strip()]
    if not written:
        return det

    snippets = [
        {
            "vote": "like" if int(ev.get("vote") or 0) > 0 else "dislike",
            "reason": str(ev.get("reason_text") or "")[:120],
            "title": str(ev.get("title") or "")[:60],
        }
        for ev in written[:15]
    ]
    system_prompt = (
        "Distill wallpaper feedback into compact JSON separating concrete visual subjects from aesthetic criteria. "
        "A note says what the user wants whatever the vote: 'focus on narrow alleys instead of wide panoramas' "
        "on a dislike means they WANT narrow alleys, so put wishes in likes/subject_boosts and only the unwanted "
        "part in dislikes/avoid lists. "
        'Return JSON with keys "likes", "dislikes", "boost_tags", "avoid_tags", '
        '"aesthetic_rubric", "subject_boosts", "avoid_subjects" (arrays of short strings, max 8 each).'
    )
    user_content = json.dumps({"existing": det, "feedback": snippets})

    parsed: dict[str, Any] | None = None
    if llm is not None and llm.resolve_backend()[0] != "none":
        try:
            parsed, _provider = await llm.chat_json(
                session,
                system_prompt=system_prompt,
                messages=[{"role": "user", "content": user_content}],
                temperature=0.2,
                timeout_s=20.0,
            )
        except Exception as exc:
            LOG.debug("LLM taste distillation fallback used (%s)", exc)
            parsed = None
    elif config.ollama_enabled:
        payload = {
            "model": config.ollama_model,
            "stream": False,
            "think": False,
            "format": "json",
            "keep_alive": config.ollama_keep_alive,
            "options": {"temperature": 0.2},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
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
            raw_parsed = json.loads(content)
            if isinstance(raw_parsed, dict):
                parsed = raw_parsed
        except Exception as exc:
            LOG.debug("Ollama taste distillation fallback used (%s)", exc)
            return det
    else:
        return det

    if not isinstance(parsed, dict):
        return det
    out = dict(det)
    for key in (
        "likes",
        "dislikes",
        "boost_tags",
        "avoid_tags",
        "aesthetic_rubric",
        "subject_boosts",
        "avoid_subjects",
    ):
        vals = parsed.get(key)
        if isinstance(vals, list) and vals:
            out[key] = [str(v).strip() for v in vals if str(v).strip()][:10]
    return out


# ---- Where a "Why?" note should be learned ---------------------------------------------------

# Words about photo quality, composition and general style describe taste in *any* wallpaper.
_GENERAL_TASTE_WORDS = frozenset(
    {
        "cluttered", "clutter", "busy", "messy", "chaotic", "noisy", "noise", "grainy", "grain",
        "blurry", "blur", "blurred", "soft", "sharp", "crisp", "focus", "unfocused", "dark", "darker",
        "bright", "brighter", "dim", "overexposed", "underexposed", "exposure", "saturated",
        "oversaturated", "desaturated", "washed", "contrast", "hdr", "vignette", "colors", "colours",
        "color", "colour", "colorful", "colourful", "palette", "tones", "warm", "cool", "cold",
        "moody", "calm", "minimal", "minimalist", "simple", "clean", "composition", "framing",
        "framed", "crop", "cropped", "centered", "symmetry", "quality", "resolution", "pixelated",
        "compressed", "artifacts", "watermark", "text", "logo", "logos", "signature", "border",
        "collage", "people", "person", "faces", "face", "crowd", "crowds", "portrait", "selfie",
        "fake", "cgi", "render", "rendered", "cartoon", "illustration", "painting", "drawing",
        "photoshop", "photoshopped", "edited", "filter", "filtered", "cheesy", "cliche", "boring",
        "dull", "generic", "stock", "technically", "aesthetic", "ugly", "photo", "photos",
        "photograph", "shot", "image", "picture", "lighting", "light", "lit", "style", "mood",
    }
)
_GENERAL_TASTE_PHRASES = ("low quality", "out of focus", "not a good photo", "bad photo", "too much going on")
# Words that carry no subject on their own ("too", "more", "good", ...).
_NOTE_FILLER_WORDS = frozenset(
    {
        "good", "bad", "nice", "great", "fine", "okay", "best", "worst", "better", "worse", "love",
        "like", "hate", "really", "very", "just", "bit", "little", "kind", "sort", "more", "less",
        "too", "much", "many", "not", "no", "fewer", "lot", "lots", "enough", "way", "quite", "pretty",
        "want", "wants", "need", "prefer", "please", "show", "keep", "less", "small", "big", "large",
        "technically", "also", "only", "maybe", "again", "never", "always", "here", "one", "ones",
    }
)


def classify_feedback_scope(reason: str, theme: dict[str, Any]) -> str:
    """Quick guess at where a note should be learned: "theme" (this theme's subject matter),
    "global" (taste in any wallpaper: quality, composition, clutter, people, style) or "both".

    Meta themes (Favorites, Discover) have no taste profile of their own, so their notes go global.
    """
    text = " ".join(str(reason or "").lower().split())
    if not text:
        return "both"
    if theme.get("kind") != "custom":
        return "global"
    words = set(re.findall(r"[a-z]+", text))
    general = bool(words & _GENERAL_TASTE_WORDS) or any(p in text for p in _GENERAL_TASTE_PHRASES)
    subject_words = {
        w for w in words - _GENERAL_TASTE_WORDS - _STOPWORDS - _NOTE_FILLER_WORDS if len(w) > 2
    }
    if general and subject_words:
        return "both"
    if general:
        return "global"
    return "theme"


async def classify_feedback_scope_llm(
    session: aiohttp.ClientSession,
    llm: Any,
    *,
    reason: str,
    theme_name: str,
    theme_prompt: str,
    timeout_s: float = 12.0,
) -> str | None:
    """Ask the curator model where a note applies; None when it can't say."""
    system_prompt = (
        "You decide where a wallpaper app should learn from a short feedback note. Reply only with "
        'JSON {"scope": "theme" | "global" | "both"}. "theme": the note is about this theme\'s '
        "subject or content. \"global\": a general taste that should apply to every theme (photo "
        'quality, composition, clutter, brightness, colours, people, text, style). "both": it says '
        "something about each."
    )
    user = f"Theme: {theme_name} (prompt: {theme_prompt}). Note about one of its wallpapers: {reason}"
    data, _provider = await llm.chat_json(
        session,
        system_prompt=system_prompt,
        messages=[{"role": "user", "content": user}],
        temperature=0.0,
        timeout_s=timeout_s,
    )
    scope = str((data or {}).get("scope") or "").strip().lower() if isinstance(data, dict) else ""
    return scope if scope in ("theme", "global", "both") else None
