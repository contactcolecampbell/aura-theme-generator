"""Wallpaper scoring, taste preference learning, and reappearance scheduling engine."""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass
from typing import Any

from aura.config import AuraConfig
from aura.db import AuraDB
from aura.imaging import ImageFeatures, features_from_dict
from aura.intelligence import extract_keywords
from aura.solar import SolarState, luma_matches_solar


@dataclass(frozen=True)
class SelectionDecision:
    """Result of selecting the next wallpaper for a theme & solar phase."""

    wallpaper: dict[str, Any] | None
    was_replay: bool
    reason: str


@dataclass(frozen=True)
class VisualPreference:
    """Learned visual feature centroids from user feedback."""

    like_luma: float | None
    like_sat: float | None
    like_busy: float | None
    dislike_luma: float | None
    dislike_sat: float | None
    dislike_busy: float | None
    like_count: int
    dislike_count: int


def compute_replay_probability(
    n_eligible: int, *, p_max: float = 0.35, k: float = 6.0
) -> float:
    """Compute bounded replay probability p_max * (1 - exp(-N / k))."""
    if n_eligible <= 0 or p_max <= 0.0:
        return 0.0
    return float(p_max * (1.0 - math.exp(-float(n_eligible) / max(0.1, k))))


def compute_recency_ramp(
    elapsed_hours: float, *, cooldown_hours: float = 48.0, ramp_days: float = 14.0
) -> float:
    """Ramp weight smoothly from 0.15 at cooldown floor to 1.0 at ramp_days."""
    if elapsed_hours < cooldown_hours:
        return 0.0
    ramp_end_hours = max(cooldown_hours + 1.0, ramp_days * 24.0)
    if elapsed_hours >= ramp_end_hours:
        return 1.0
    frac = (elapsed_hours - cooldown_hours) / (ramp_end_hours - cooldown_hours)
    return 0.15 + 0.85 * frac


def compute_favorite_weight(
    upvotes: int,
    elapsed_hours: float,
    *,
    alpha: float = 0.8,
    cooldown_hours: float = 48.0,
    ramp_days: float = 14.0,
    enforce_cooldown: bool = True,
) -> float:
    """Sublinear logarithmic upvote weighting multiplied by recency ramp."""
    u = max(1, int(upvotes))
    u_weight = 1.0 + alpha * math.log(u)
    if enforce_cooldown:
        recency = compute_recency_ramp(
            elapsed_hours, cooldown_hours=cooldown_hours, ramp_days=ramp_days
        )
    else:
        recency = max(0.15, min(1.0, elapsed_hours / max(1.0, cooldown_hours)))
    return float(u_weight * recency)


def build_visual_preference(samples: list[dict[str, Any]]) -> VisualPreference:
    """Compute weighted visual centroids from past upvoted and downvoted wallpapers."""
    like_w_sum = 0.0
    like_luma = 0.0
    like_sat = 0.0
    like_busy = 0.0
    like_n = 0

    dislike_luma = 0.0
    dislike_sat = 0.0
    dislike_busy = 0.0
    dislike_n = 0

    for row in samples:
        luma = row.get("mean_luma")
        if luma is None:
            continue
        sat = float(row.get("saturation") or 0.3)
        busy = float(row.get("busyness") or 0.3)
        vote = int(row.get("vote") or 0)
        if vote > 0 and row.get("status") != "banned":
            upvotes = max(1, int(row.get("upvotes") or 1))
            w = 1.0 + 0.5 * math.log(upvotes)
            like_w_sum += w
            like_luma += w * float(luma)
            like_sat += w * sat
            like_busy += w * busy
            like_n += 1
        elif vote < 0 or row.get("status") == "banned":
            dislike_luma += float(luma)
            dislike_sat += sat
            dislike_busy += busy
            dislike_n += 1

    return VisualPreference(
        like_luma=(like_luma / like_w_sum) if like_w_sum > 0 else None,
        like_sat=(like_sat / like_w_sum) if like_w_sum > 0 else None,
        like_busy=(like_busy / like_w_sum) if like_w_sum > 0 else None,
        dislike_luma=(dislike_luma / dislike_n) if dislike_n > 0 else None,
        dislike_sat=(dislike_sat / dislike_n) if dislike_n > 0 else None,
        dislike_busy=(dislike_busy / dislike_n) if dislike_n > 0 else None,
        like_count=like_n,
        dislike_count=dislike_n,
    )


MUSIC_MOOD_SCORE_LIMIT = 0.65


def _mood_unit(mood_target: dict[str, Any], key: str, default: float) -> float:
    raw = mood_target.get(key)
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val):
        return default
    return max(0.0, min(1.0, val))


def music_mood_score(
    features: ImageFeatures,
    *,
    tags: list[str],
    title: str,
    mood_target: dict[str, Any],
) -> float:
    """Bounded score in [-0.65, +0.65] aligning a wallpaper with live music energy/valence/hue/keywords."""
    energy = _mood_unit(mood_target, "energy", 0.5)
    valence = _mood_unit(mood_target, "valence", 0.5)
    total = 0.0

    # Saturation follows energy/valence
    target_sat = 0.15 + 0.55 * (0.6 * energy + 0.4 * valence)
    total += max(-0.25, min(0.25, 0.25 - 1.0 * abs(features.saturation - target_sat)))

    # Busyness: calm music prefers calm images, energetic music tolerates busier ones
    target_busy = 0.12 + 0.6 * energy
    busy_term = 0.2 - 0.8 * abs(features.busyness - target_busy)
    if energy < 0.35 and features.busyness > target_busy:
        busy_term -= 0.5 * (features.busyness - target_busy)
    total += max(-0.25, min(0.2, busy_term))

    # Circular hue proximity (only when the wallpaper actually has a meaningful hue)
    hue_bias = mood_target.get("hue_bias_deg")
    if hue_bias is not None and not isinstance(hue_bias, bool):
        try:
            hue_target = float(hue_bias) % 360.0
        except (TypeError, ValueError):
            hue_target = None
        wp_hue = features.dominant_hue_deg
        if (
            hue_target is not None
            and wp_hue is not None
            and math.isfinite(float(wp_hue))
            and features.saturation >= 0.08
        ):
            diff = abs(((float(wp_hue) - hue_target + 540.0) % 360.0) - 180.0)
            total += max(-0.2, min(0.2, 0.2 - 0.4 * (diff / 180.0) * 1.5))

    # Keyword / visual-motif overlap with title + tags
    terms: list[str] = []
    for key in ("keywords", "visual_motifs"):
        raw = mood_target.get(key)
        if isinstance(raw, (list, tuple, set)):
            terms.extend(str(t).strip().lower() for t in raw if str(t).strip())
    if terms:
        haystack = " ".join([title.lower()] + [str(t).lower() for t in tags])
        hits = sum(1 for t in dict.fromkeys(terms) if t in haystack)
        total += min(0.2, 0.08 * hits)

    limit = MUSIC_MOOD_SCORE_LIMIT
    return float(max(-limit, min(limit, total)))


def score_candidate(
    features: ImageFeatures,
    *,
    tags: list[str],
    title: str,
    source: str,
    target_luma_range: tuple[float, float],
    display_w: int,
    display_h: int,
    prompt_terms: list[str],
    boost_tags: list[str],
    avoid_tags: list[str],
    visual_pref: VisualPreference | None = None,
    recent_sources: list[str] | None = None,
    jitter: float = 0.0,
    mood_target: dict[str, Any] | None = None,
) -> float:
    """Score a wallpaper candidate from solar luma fit, display fit, tags, and taste.

    ``mood_target`` (live music mood) adds a bounded +/-0.65 bonus so solar luma fit stays dominant.
    """
    score = 1.0

    # 1. Solar luminance fit (dominant factor so daytime/nighttime photos don't mix)
    lo, hi = target_luma_range
    mid = 0.5 * (lo + hi)
    if lo <= features.mean_luma <= hi:
        score += 0.75 - 0.55 * abs(features.mean_luma - mid)
    else:
        dist = min(abs(features.mean_luma - lo), abs(features.mean_luma - hi))
        score -= min(3.5, dist * 6.0)

    # 2. Resolution & aspect ratio fit
    if features.width > 0 and features.height > 0:
        if features.width >= display_w and features.height >= display_h:
            score += 0.25
        elif features.width >= int(display_w * 0.75) and features.height >= int(display_h * 0.75):
            score += 0.10
        else:
            score -= 0.75

        display_ar = display_w / max(1, display_h)
        cand_ar = features.width / features.height
        ar_diff = abs(cand_ar - display_ar) / display_ar
        score -= min(0.6, ar_diff * 0.8)

    # 3. Text & tag alignment with prompt + learned taste
    haystack = " ".join([title.lower()] + [str(t).lower() for t in tags])
    haystack_tokens = set(extract_keywords(haystack, limit=30))
    for term in prompt_terms:
        if term in haystack_tokens or term in haystack:
            score += 0.18
    for tag in boost_tags:
        t_low = tag.lower()
        if t_low in haystack_tokens or t_low in haystack:
            score += 0.28
    for tag in avoid_tags:
        t_low = tag.lower()
        if t_low in haystack_tokens or t_low in haystack:
            score -= 0.75

    # 4. Learned visual centroid bonus/penalty
    if visual_pref is not None:
        if visual_pref.like_count > 0 and visual_pref.like_luma is not None:
            d_like = (
                abs(features.mean_luma - visual_pref.like_luma)
                + abs(features.saturation - (visual_pref.like_sat or 0.3))
                + abs(features.busyness - (visual_pref.like_busy or 0.3))
            ) / 3.0
            score += max(-0.2, 0.40 - d_like * 0.8)
        if visual_pref.dislike_count > 0 and visual_pref.dislike_luma is not None:
            d_dis = (
                abs(features.mean_luma - visual_pref.dislike_luma)
                + abs(features.saturation - (visual_pref.dislike_sat or 0.3))
                + abs(features.busyness - (visual_pref.dislike_busy or 0.3))
            ) / 3.0
            if d_dis < 0.15:
                score -= (0.15 - d_dis) * 1.8

    # 5. Source diversity bonus
    if recent_sources and source not in recent_sources[:3]:
        score += 0.12

    # 6. Live music mood alignment (bounded; None keeps legacy behavior exactly)
    if mood_target:
        score += music_mood_score(features, tags=tags, title=title, mood_target=mood_target)

    return float(score + jitter)


def _weighted_sample(
    items: list[dict[str, Any]],
    weights: list[float],
    rng: random.Random,
) -> dict[str, Any]:
    total = sum(max(0.0, w) for w in weights)
    if total <= 0.0:
        return items[0]
    pick = rng.uniform(0.0, total)
    upto = 0.0
    for item, w in zip(items, weights):
        upto += max(0.0, w)
        if upto >= pick:
            return item
    return items[-1]


def _phase_fallbacks(solar_phase: str) -> list[str]:
    if solar_phase == "day":
        return ["day", "dawn"]
    if solar_phase == "night":
        return ["night", "dusk"]
    if solar_phase == "dawn":
        return ["dawn", "day", "night"]
    return ["dusk", "night", "day"]


def _wp_matches_solar(wp: dict[str, Any], solar_state: SolarState) -> bool:
    p90 = (wp.get("palette") or {}).get("p90_luma")
    return luma_matches_solar(
        wp.get("mean_luma"),
        p90,
        solar_state.phase,
        solar_state.is_dark,
    )


def _luma_distance(wp: dict[str, Any], target_luma_range: tuple[float, float]) -> float:
    luma = wp.get("mean_luma")
    if luma is None:
        return 0.25
    mid = 0.5 * (target_luma_range[0] + target_luma_range[1])
    return abs(float(luma) - mid)


def _is_valid_non_banned(db: AuraDB, wp: dict[str, Any]) -> bool:
    if wp.get("status") == "banned":
        return False
    if db.is_phash_banned(wp.get("phash"), max_hamming=6):
        return False
    return True


def _is_ai_allowed(wp: dict[str, Any], config: AuraConfig) -> bool:
    return wp.get("source") != "ai_gen" or bool(config.ai_wallpapers_enabled)


AI_MIX_WINDOW = 20  # wallpapers shown recently that the AI/photo mix is measured over


def _ai_mix_gate(
    db: AuraDB, config: AuraConfig, candidates: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], bool]:
    """Keep AI wallpapers within `ai_wallpaper_ratio` of what is shown.

    Counts the AI share of the last AI_MIX_WINDOW shown wallpapers. When showing one more AI
    wallpaper would push that share above the ratio, AI candidates are dropped, as long as a photo
    is left to show (a photo-less pool still shows AI rather than nothing). Returns the candidates
    and whether the share is under the ratio, so the caller can lean toward AI.
    """
    if not config.ai_wallpapers_enabled:
        return candidates, False
    ratio = max(0.0, min(1.0, float(config.ai_wallpaper_ratio)))
    recent = db.get_recent_history(AI_MIX_WINDOW)
    ai_shown = sum(1 for h in recent if h.get("source") == "ai_gen")
    if ratio < 1.0 and (ai_shown + 1) / (len(recent) + 1) > ratio:
        photos = [wp for wp in candidates if wp.get("source") != "ai_gen"]
        if photos:
            return photos, False
        return candidates, False
    under = ratio > 0.0 and (not recent or ai_shown / len(recent) < ratio)
    return candidates, under


def select_next_wallpaper(
    db: AuraDB,
    theme: dict[str, Any],
    solar_state: SolarState,
    config: AuraConfig,
    *,
    now: float | None = None,
    rng: random.Random | None = None,
    allow_luma_fallback: bool = False,
    mood_target: dict[str, Any] | None = None,
) -> SelectionDecision:
    """Select the next wallpaper according to theme kind, solar phase, bans, and replay math."""
    ts = now if now is not None else time.time()
    rand = rng or random.Random()
    current_seq = db.get_current_seq()
    current_wp = db.get_current_wallpaper()
    current_wp_id = current_wp["id"] if current_wp else None
    last_hist = db.get_last_history_entry()
    last_was_replay = bool(last_hist and last_hist.get("was_replay"))
    kind = theme["kind"]

    # ---- MODE 1: FAVORITES THEME (cycles ONLY favorited wallpapers) ----
    if kind == "favorites":
        all_favs = [
            wp for wp in db.get_all_favorites() if _is_valid_non_banned(db, wp)
        ]
        if not all_favs:
            return SelectionDecision(None, False, "no_favorites")

        # Prefer favorites matching both solar phase and luminance range
        phase_matched: list[dict[str, Any]] = []
        for wp in all_favs:
            if not _wp_matches_solar(wp, solar_state):
                continue
            phases = db.get_favorite_phases(wp["id"])
            if solar_state.phase in phases or wp.get("mean_luma") is not None:
                phase_matched.append(wp)
        pool = phase_matched if phase_matched else sorted(
            all_favs, key=lambda w: _luma_distance(w, solar_state.target_luma_range)
        )

        # Avoid immediate repeat when more than 1 favorite exists
        if len(pool) > 1 and current_wp_id is not None:
            non_current = [wp for wp in pool if wp["id"] != current_wp_id]
            if non_current:
                pool = non_current

        # First try strict cooldown favorites
        strict: list[tuple[dict[str, Any], float]] = []
        for wp in pool:
            elapsed_h = (ts - float(wp.get("last_shown_at") or 0.0)) / 3600.0
            seq_gap = current_seq - int(wp.get("last_shown_seq") or -999999)
            if (
                elapsed_h >= config.replay_cooldown_hours
                and seq_gap >= config.replay_cooldown_min_seq
            ):
                w = compute_favorite_weight(
                    int(wp.get("upvotes") or 1),
                    elapsed_h,
                    alpha=config.replay_alpha,
                    cooldown_hours=config.replay_cooldown_hours,
                    ramp_days=config.replay_ramp_days,
                    enforce_cooldown=True,
                )
                strict.append((wp, w))

        if strict:
            chosen = _weighted_sample(
                [x[0] for x in strict], [x[1] for x in strict], rand
            )
            return SelectionDecision(chosen, True, "favorites_cooldown_replay")

        # Small-pool fallback: exclude most recently shown half to guarantee rotation
        pool_sorted_lru = sorted(
            pool, key=lambda w: float(w.get("last_shown_at") or 0.0)
        )
        keep_count = max(1, len(pool_sorted_lru) - max(1, len(pool_sorted_lru) // 2))
        lru_pool = pool_sorted_lru[:keep_count]
        weights = [
            compute_favorite_weight(
                int(wp.get("upvotes") or 1),
                max(0.1, (ts - float(wp.get("last_shown_at") or 0.0)) / 3600.0),
                alpha=config.replay_alpha,
                cooldown_hours=config.replay_cooldown_hours,
                ramp_days=config.replay_ramp_days,
                enforce_cooldown=False,
            )
            for wp in lru_pool
        ]
        chosen = _weighted_sample(lru_pool, weights, rand)
        return SelectionDecision(chosen, True, "favorites_lru_replay")

    # ---- MODE 2: DISCOVER THEME (all-new wallpapers inspired by favorites) ----
    if kind == "discover":
        seen_candidates: list[dict[str, Any]] = []
        for ph in _phase_fallbacks(solar_state.phase):
            batch = db.get_queued_candidates(
                theme["id"], ph, require_unseen=True, limit=60
            )
            for wp in batch:
                if wp.get("show_count", 0) > 0 or wp.get("status") != "queued":
                    continue
                if not _is_ai_allowed(wp, config):
                    continue
                if not _is_valid_non_banned(db, wp):
                    continue
                if not _wp_matches_solar(wp, solar_state):
                    continue
                if db.is_phash_seen(wp.get("phash"), max_hamming=8):
                    continue
                if all(existing["id"] != wp["id"] for existing in seen_candidates):
                    seen_candidates.append(wp)
            if len(seen_candidates) >= 12:
                break

        if not seen_candidates and allow_luma_fallback:
            for ph in ("dawn", "day", "dusk", "night"):
                for wp in db.get_queued_candidates(theme["id"], ph, require_unseen=True, limit=40):
                    if wp.get("show_count", 0) > 0 or wp.get("status") != "queued":
                        continue
                    if not _is_ai_allowed(wp, config):
                        continue
                    if not _is_valid_non_banned(db, wp) or db.is_phash_seen(wp.get("phash"), max_hamming=8):
                        continue
                    if all(existing["id"] != wp["id"] for existing in seen_candidates):
                        seen_candidates.append(wp)
            seen_candidates.sort(key=lambda w: _luma_distance(w, solar_state.target_luma_range))

        if not seen_candidates:
            return SelectionDecision(None, False, "discover_pool_empty")
        seen_candidates, _ai_under = _ai_mix_gate(db, config, seen_candidates)

        # Re-rank using global favorite taste + small exploration noise
        global_taste = db.get_global_taste()
        vis_pref = build_visual_preference(db.get_feedback_visual_samples(None))
        recent_sources = [h.get("source") or "" for h in db.get_recent_history(5)]
        fav_tags: list[str] = []
        for fav in db.get_all_favorites()[:10]:
            fav_tags.extend([str(t) for t in (fav.get("tags") or [])])

        best_wp = seen_candidates[0]
        best_score = -1e9
        for wp in seen_candidates:
            feats = features_from_dict(
                {
                    "mean_luma": wp.get("mean_luma"),
                    "saturation": wp.get("saturation"),
                    "busyness": wp.get("busyness"),
                    "dominant_hue_deg": wp.get("dominant_hue"),
                },
                width=int(wp.get("width") or 0),
                height=int(wp.get("height") or 0),
                phash=int(wp.get("phash") or 0),
            )
            sc = score_candidate(
                feats,
                tags=wp.get("tags") or [],
                title=str(wp.get("title") or ""),
                source=str(wp.get("source") or ""),
                target_luma_range=solar_state.target_luma_range,
                display_w=2560,
                display_h=1600,
                prompt_terms=fav_tags[:12],
                boost_tags=list(global_taste.get("boost_tags") or []),
                avoid_tags=list(global_taste.get("avoid_tags") or []),
                visual_pref=vis_pref,
                recent_sources=recent_sources,
                jitter=rand.uniform(0.0, 0.04),
                mood_target=mood_target,
            )
            # Blend with DB match_score
            total_sc = 0.5 * float(wp.get("match_score") or 0.0) + sc
            if _ai_under and wp.get("source") == "ai_gen":
                total_sc += 0.25
            if total_sc > best_score:
                best_score = total_sc
                best_wp = wp

        return SelectionDecision(best_wp, False, "discover_fresh")

    # ---- MODE 3: CUSTOM THEME (fresh discoveries + capped cooldown-gated favorite replays) ----
    fresh_candidates: list[dict[str, Any]] = []
    used_luma_fallback = False
    for ph in _phase_fallbacks(solar_state.phase):
        batch = db.get_queued_candidates(
            theme["id"], ph, require_unseen=True, limit=60
        )
        for wp in batch:
            if not _is_ai_allowed(wp, config):
                continue
            if not _is_valid_non_banned(db, wp):
                continue
            if not _wp_matches_solar(wp, solar_state):
                continue
            if all(existing["id"] != wp["id"] for existing in fresh_candidates):
                fresh_candidates.append(wp)
        if fresh_candidates:
            break

    if not fresh_candidates and allow_luma_fallback:
        fallback_order = list(dict.fromkeys(_phase_fallbacks(solar_state.phase) + ["dawn", "day", "dusk", "night"]))
        for ph in fallback_order:
            for wp in db.get_queued_candidates(theme["id"], ph, require_unseen=True, limit=40):
                if not _is_ai_allowed(wp, config):
                    continue
                if not _is_valid_non_banned(db, wp):
                    continue
                if all(existing["id"] != wp["id"] for existing in fresh_candidates):
                    fresh_candidates.append(wp)
        if fresh_candidates:
            fresh_candidates.sort(key=lambda w: _luma_distance(w, solar_state.target_luma_range))
            used_luma_fallback = True

    # Build eligible favorites for this theme & phase meeting BOTH cooldown floors
    theme_favs = [
        wp for wp in db.get_all_favorites(theme["id"]) if _is_valid_non_banned(db, wp)
    ]
    eligible_favs: list[tuple[dict[str, Any], float]] = []
    acceptable_phases = {solar_state.phase}
    if solar_state.phase in ("dawn", "dusk"):
        acceptable_phases.update(("dawn", "dusk"))

    for wp in theme_favs:
        if wp["id"] == current_wp_id:
            continue
        if not _wp_matches_solar(wp, solar_state):
            continue
        wp_phases = db.get_favorite_phases(wp["id"])
        lo, hi = solar_state.target_luma_range
        luma_ok = wp.get("mean_luma") is not None and (lo - 0.05) <= float(wp["mean_luma"]) <= (hi + 0.05)
        if not (wp_phases & acceptable_phases) and not luma_ok:
            continue

        elapsed_h = (ts - float(wp.get("last_shown_at") or 0.0)) / 3600.0
        seq_gap = current_seq - int(wp.get("last_shown_seq") or -999999)
        if (
            elapsed_h >= config.replay_cooldown_hours
            and seq_gap >= config.replay_cooldown_min_seq
        ):
            w = compute_favorite_weight(
                int(wp.get("upvotes") or 1),
                elapsed_h,
                alpha=config.replay_alpha,
                cooldown_hours=config.replay_cooldown_hours,
                ramp_days=config.replay_ramp_days,
                enforce_cooldown=True,
            )
            eligible_favs.append((wp, w))

    p_replay = compute_replay_probability(
        len(eligible_favs), p_max=config.replay_p_max, k=config.replay_k
    )

    if eligible_favs and (
        not fresh_candidates or (not last_was_replay and rand.random() < p_replay)
    ):
        chosen = _weighted_sample(
            [x[0] for x in eligible_favs], [x[1] for x in eligible_favs], rand
        )
        return SelectionDecision(chosen, True, "theme_favorite_replay")

    if fresh_candidates:
        if used_luma_fallback:
            return SelectionDecision(fresh_candidates[0], False, "theme_fallback")
        fresh_candidates, ai_under = _ai_mix_gate(db, config, fresh_candidates)
        # Pick highest match_score among top candidates, interleaving AI picks with real photos
        recent_sources = [str(h.get("source") or "") for h in db.get_recent_history(3)]
        # Music mood widens the pool slightly so mood alignment can actually influence the pick
        top = fresh_candidates[: (10 if mood_target else 4)]

        def _mood_rank(wp: dict[str, Any]) -> float:
            feats = features_from_dict(
                {
                    "mean_luma": wp.get("mean_luma"),
                    "saturation": wp.get("saturation"),
                    "busyness": wp.get("busyness"),
                    "dominant_hue_deg": wp.get("dominant_hue"),
                },
                width=int(wp.get("width") or 0),
                height=int(wp.get("height") or 0),
                phash=int(wp.get("phash") or 0),
            )
            return 0.5 * score_candidate(
                feats,
                tags=wp.get("tags") or [],
                title=str(wp.get("title") or ""),
                source=str(wp.get("source") or ""),
                target_luma_range=solar_state.target_luma_range,
                display_w=2560,
                display_h=1600,
                prompt_terms=[],
                boost_tags=[],
                avoid_tags=[],
                mood_target=mood_target,
            )

        def _fresh_rank(wp: dict[str, Any]) -> float:
            sc = float(wp.get("match_score") or 0.0) + rand.uniform(0.0, 0.03)
            if mood_target:
                sc += _mood_rank(wp)
            if config.ai_wallpapers_enabled and config.ai_wallpaper_ratio > 0.0:
                is_ai = wp.get("source") == "ai_gen"
                if recent_sources[:1] == ["ai_gen"] and not is_ai:
                    sc += 0.35
                elif ai_under and is_ai:
                    sc += 0.25
            return sc

        best = max(top, key=_fresh_rank)
        return SelectionDecision(best, False, "theme_fresh")

    return SelectionDecision(None, False, "theme_pool_empty")
