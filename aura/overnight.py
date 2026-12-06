"""When and what Aura draws overnight: full-size AI wallpapers while nobody uses the computer.

Big local renders take minutes (Krea 2 at a 2560x1600 screen's full size: about 3 min), so they run
in an overnight window (default 01:00-06:00 local time), only while the session is locked, on AC
power and with the computer otherwise idle. Each one is queued for a solar phase of the coming day;
the lock screen pauses rotation, so they are still unseen in the morning.

In ``auto`` mode (the default), Aura predicts tonight's target from recent daily cycling history
(recency-weighted quantile over completed cycle days, empirical Bayes AI share and per-phase mix)
and only draws the per-phase shortfall beyond unseen AI wallpapers already queued.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import math
import os
from pathlib import Path
import time
from typing import Any

OVERNIGHT_BATCH = "overnight"  # wallpapers.gen_batch for wallpapers drawn by the overnight batch
NIGHTSHIFT_STATE_MAX_AGE_S = 600.0
PHASE_ORDER: tuple[str, ...] = ("day", "night", "dusk", "dawn")
# Share of the night's renders per solar phase: day and night (the evening) are most of what is on
# screen; dawn and dusk last under an hour each.
PHASE_WEIGHTS: dict[str, float] = {"day": 0.4, "night": 0.4, "dusk": 0.1, "dawn": 0.1}
# Whether each phase's wallpaper is meant to be dark (as the prefetcher's pre-warm assumes).
PHASE_IS_DARK: dict[str, bool] = {"dawn": False, "day": False, "dusk": True, "night": True}

# Auto prediction parameters
AUTO_LOOKBACK_DAYS = 28
AUTO_HALF_LIFE_DAYS = 7.0
AUTO_DEMAND_QUANTILE = 0.70  # newsvendor quantile: unused renders roll over, dry queues starve the day
AUTO_AI_SHARE_PRIOR_SHOWS = 15.0  # Bayesian shrinkage toward ai_wallpaper_ratio
AUTO_PHASE_PRIOR_SHOWS = 10.0  # Bayesian shrinkage toward PHASE_WEIGHTS
AUTO_DEFAULT_COUNT = 4  # fallback when zero completed active days exist in history
AUTO_MIN_COUNT = 1
AUTO_MAX_COUNT = 30
AUTO_MAX_RENDERS_PER_HOUR = 12  # conservative ~5 min/render budget per overnight window hour
AUTO_CACHE_SHARE = 0.35
AUTO_EST_WALLPAPER_MB = 1.5


@dataclass(frozen=True)
class OvernightPrediction:
    """Predicted overnight AI wallpaper budget and per-phase shortfall."""

    target: int
    to_draw: int
    already_queued: int
    phase_targets: dict[str, int]
    phase_deficits: dict[str, int]
    phase_weights: dict[str, float]
    history_days: int
    predicted_daily_cycles: float
    effective_ai_share: float
    cap: int
    used_fallback: bool


@dataclass(frozen=True)
class NightshiftSchedule:
    """Dynamic overnight window and readiness reported by nightshiftd."""

    start_min: int
    end_min: int
    state: str
    overnight_ready: bool
    managed: bool = True


def in_window(now: datetime, start_hour: int, end_hour: int) -> bool:
    """True from start_hour:00 up to end_hour:00 local time; the window may wrap past midnight."""
    if start_hour == end_hour:
        return False
    if start_hour < end_hour:
        return start_hour <= now.hour < end_hour
    return now.hour >= start_hour or now.hour < end_hour


def window_start(now: datetime, start_hour: int) -> datetime:
    """When the overnight window that contains (or last contained) `now` began."""
    start = now.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    return start if now >= start else start - timedelta(days=1)


def window_hours(start_hour: int, end_hour: int) -> int:
    """Length of the overnight window in hours (0 if disabled via equal endpoints)."""
    s = int(start_hour) % 24
    e = int(end_hour) % 24
    if s == e:
        return 0
    return (e - s) % 24


def in_minute_window(now: datetime, start_min: int, end_min: int) -> bool:
    """True from start_min up to end_min local minutes-since-midnight; may wrap past midnight."""
    s = int(start_min) % 1440
    e = int(end_min) % 1440
    if s == e:
        return False
    cur = now.hour * 60 + now.minute
    if s < e:
        return s <= cur < e
    return cur >= s or cur < e


def window_start_minutes(now: datetime, start_min: int) -> datetime:
    """When the minute-precision overnight window containing (or last containing) `now` began."""
    m = int(start_min) % 1440
    start = now.replace(hour=m // 60, minute=m % 60, second=0, microsecond=0)
    return start if now >= start else start - timedelta(days=1)


def window_hours_minutes(start_min: int, end_min: int) -> float:
    """Length of the minute-precision overnight window in hours (0.0 if equal endpoints)."""
    s = int(start_min) % 1440
    e = int(end_min) % 1440
    if s == e:
        return 0.0
    return ((e - s) % 1440) / 60.0


def format_minute_hhmm(minute: int) -> str:
    """Format minutes-since-midnight (0..1439) as HH:MM."""
    m = int(minute) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def _default_nightshift_state_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime_dir:
        return Path(runtime_dir) / "nightshift" / "state.json"
    return Path(f"/run/user/{os.getuid()}/nightshift/state.json")


def read_nightshift_schedule(
    state_path: Path | None = None,
    window_path: Path | None = None,
    now: float | None = None,
) -> NightshiftSchedule | None:
    """Read fresh nightshiftd runtime state. Returns None when missing, malformed, or stale."""
    del window_path  # durable cache is owned by nightshiftd; runtime freshness is authoritative
    path = state_path if state_path is not None else _default_nightshift_state_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None

    version = raw.get("version")
    if isinstance(version, bool) or version != 1:
        return None

    updated_at = raw.get("updated_at")
    if isinstance(updated_at, bool) or not isinstance(updated_at, (int, float)):
        return None
    updated_f = float(updated_at)
    if not math.isfinite(updated_f):
        return None

    now_ts = time.time() if now is None else float(now)
    if not math.isfinite(now_ts):
        return None
    age = now_ts - updated_f
    if age < -30.0 or age > NIGHTSHIFT_STATE_MAX_AGE_S:
        return None

    start_min = raw.get("window_start_min")
    end_min = raw.get("window_end_min")
    if isinstance(start_min, bool) or not isinstance(start_min, int) or not (0 <= start_min <= 1439):
        return None
    if isinstance(end_min, bool) or not isinstance(end_min, int) or not (0 <= end_min <= 1439):
        return None

    state = raw.get("state")
    if not isinstance(state, str) or not state.strip():
        return None

    overnight_ready = state in ("OVERNIGHT_READY", "RUNNING")
    return NightshiftSchedule(
        start_min=start_min,
        end_min=end_min,
        state=state,
        overnight_ready=overnight_ready,
        managed=True,
    )


def cycle_day_for_timestamp(ts: float, start_hour: int) -> date:
    """Map a Unix timestamp to its 24h cycle day anchored at `start_hour`:00 local time."""
    return (datetime.fromtimestamp(ts) - timedelta(hours=int(start_hour) % 24)).date()


def weighted_quantile(pairs: Sequence[tuple[float, float]], q: float) -> float:
    """Compute a linearly interpolated weighted quantile using midpoint empirical CDF positions."""
    valid = [(float(v), float(w)) for v, w in pairs if float(w) > 0.0]
    if not valid:
        return 0.0
    valid.sort(key=lambda pair: pair[0])
    total_w = sum(w for _, w in valid)
    if total_w <= 0.0:
        return 0.0

    points: list[tuple[float, float]] = []
    cum = 0.0
    for val, w in valid:
        p = (cum + 0.5 * w) / total_w
        points.append((p, val))
        cum += w

    q_clamped = max(0.0, min(1.0, float(q)))
    if q_clamped <= points[0][0]:
        return points[0][1]
    if q_clamped >= points[-1][0]:
        return points[-1][1]

    for (p0, v0), (p1, v1) in zip(points, points[1:]):
        if q_clamped <= p1:
            if p1 <= p0:
                return v1
            frac = (q_clamped - p0) / (p1 - p0)
            return v0 + frac * (v1 - v0)
    return points[-1][1]


def pick_phase(queued: dict[str, int], weights: dict[str, float] | None = None) -> str:
    """The phase with the fewest unseen AI wallpapers queued for its share of the day."""
    base = weights if weights is not None else PHASE_WEIGHTS
    ordered_keys = [p for p in PHASE_ORDER if p in base] + [p for p in base if p not in PHASE_ORDER]
    eligible = {phase: float(base[phase]) for phase in ordered_keys if float(base[phase]) > 0.0}
    if not eligible:
        eligible = PHASE_WEIGHTS
    return min(eligible, key=lambda phase: (queued.get(phase, 0) + 1) / eligible[phase])


def allocate_phase_targets(total: int, weights: dict[str, float]) -> dict[str, int]:
    """Distribute `total` wallpapers across solar phases using Webster/Sainte-Lague allocation."""
    targets: dict[str, int] = {p: 0 for p in PHASE_ORDER}
    n = max(0, int(total))
    if n == 0:
        return targets
    eligible = {p: float(weights.get(p, 0.0)) for p in PHASE_ORDER if float(weights.get(p, 0.0)) > 0.0}
    if not eligible:
        eligible = PHASE_WEIGHTS
    for _ in range(n):
        phase = pick_phase(targets, eligible)
        targets[phase] = targets.get(phase, 0) + 1
    return targets


def pick_phase_for_targets(
    queued: dict[str, int], targets: dict[str, int], weights: dict[str, float]
) -> str | None:
    """Pick the highest-priority phase still below its target, or None if all targets are met."""
    needy = [
        p
        for p in PHASE_ORDER
        if int(targets.get(p, 0)) > int(queued.get(p, 0)) and float(weights.get(p, 0.0)) > 0.0
    ]
    if not needy:
        return None
    return min(needy, key=lambda p: (int(queued.get(p, 0)) + 1) / float(weights[p]))


def _phase_weights_for_mode(solar_mode: str, phase_obs: dict[str, float]) -> dict[str, float]:
    mode = str(solar_mode or "auto").strip().lower()
    if mode == "light":
        return {"day": 1.0, "night": 0.0, "dusk": 0.0, "dawn": 0.0}
    if mode == "dark":
        return {"day": 0.0, "night": 1.0, "dusk": 0.0, "dawn": 0.0}
    obs_total = sum(phase_obs.values())
    denom = obs_total + AUTO_PHASE_PRIOR_SHOWS
    return {
        p: (phase_obs.get(p, 0.0) + AUTO_PHASE_PRIOR_SHOWS * PHASE_WEIGHTS[p]) / denom
        for p in PHASE_ORDER
    }


def predict_overnight_plan(
    history_rows: Sequence[dict[str, Any]],
    *,
    now: datetime,
    start_hour: int,
    end_hour: int,
    ai_wallpaper_ratio: float,
    solar_mode: str = "auto",
    queued_by_phase: dict[str, int] | None = None,
    rejected_since: int = 0,
    cache_max_mb: int = 500,
    fallback_count: int = AUTO_DEFAULT_COUNT,
    start_min: int | None = None,
    end_min: int | None = None,
) -> OvernightPrediction:
    """Predict how many AI wallpapers to keep ready overnight and which phases need topping up."""
    s_min = (int(start_hour) % 24) * 60 if start_min is None else int(start_min) % 1440
    e_min = (int(end_hour) % 24) * 60 if end_min is None else int(end_min) % 1440
    win_start = window_start_minutes(now, s_min)
    win_start_ts = win_start.timestamp()
    current_day = (datetime.fromtimestamp(win_start_ts) - timedelta(minutes=s_min)).date()
    hours = window_hours_minutes(s_min, e_min)

    window_cap = max(1, int(hours * AUTO_MAX_RENDERS_PER_HOUR)) if hours > 0 else AUTO_MAX_COUNT
    cache_cap = max(1, int(max(50, int(cache_max_mb)) * AUTO_CACHE_SHARE / AUTO_EST_WALLPAPER_MB))
    cap = max(1, min(AUTO_MAX_COUNT, window_cap, cache_cap))

    ratio = max(0.0, min(1.0, float(ai_wallpaper_ratio)))
    if ratio <= 0.0 or hours <= 0:
        weights = _phase_weights_for_mode(solar_mode, {})
        zero_map = {p: 0 for p in PHASE_ORDER}
        return OvernightPrediction(
            target=0,
            to_draw=0,
            already_queued=0,
            phase_targets=dict(zero_map),
            phase_deficits=dict(zero_map),
            phase_weights=weights,
            history_days=0,
            predicted_daily_cycles=0.0,
            effective_ai_share=ratio,
            cap=cap,
            used_fallback=False,
        )

    fresh: list[tuple[float, date, int, str, str]] = []
    for row in history_rows:
        if bool(row.get("was_replay")) or str(row.get("theme_kind") or "") == "favorites":
            continue
        raw_ts = row.get("shown_at")
        if raw_ts is None:
            continue
        try:
            ts = float(raw_ts)
        except (TypeError, ValueError):
            continue
        if ts >= win_start_ts:
            continue
        cday = (datetime.fromtimestamp(ts) - timedelta(minutes=s_min)).date()
        age_days = (current_day - cday).days - 1
        if age_days < 0 or age_days >= AUTO_LOOKBACK_DAYS:
            continue
        fresh.append(
            (ts, cday, age_days, str(row.get("solar_phase") or ""), str(row.get("source") or ""))
        )

    daily_fresh: dict[date, int] = {}
    phase_obs: dict[str, float] = {p: 0.0 for p in PHASE_ORDER}
    for _ts, cday, age_days, phase, _src in fresh:
        daily_fresh[cday] = daily_fresh.get(cday, 0) + 1
        if phase in phase_obs:
            day_weight = 0.5 ** (age_days / AUTO_HALF_LIFE_DAYS)
            phase_obs[phase] += day_weight

    phase_weights = _phase_weights_for_mode(solar_mode, phase_obs)
    history_days = len(daily_fresh)

    if history_days == 0:
        used_fallback = True
        predicted_daily_cycles = 0.0
        effective_ai_share = ratio
        target = max(AUTO_MIN_COUNT, min(cap, int(fallback_count)))
    else:
        used_fallback = False
        weighted_days = [
            (float(cnt), 0.5 ** (((current_day - day).days - 1) / AUTO_HALF_LIFE_DAYS))
            for day, cnt in daily_fresh.items()
        ]
        predicted_daily_cycles = weighted_quantile(weighted_days, AUTO_DEMAND_QUANTILE)

        first_ai_ts = min((ts for ts, _, _, _, src in fresh if src == "ai_gen"), default=None)
        if first_ai_ts is None:
            effective_ai_share = ratio
        else:
            w_ai = 0.0
            w_all = 0.0
            for ts, _cday, age_days, _phase, src in fresh:
                if ts < first_ai_ts:
                    continue
                w = 0.5 ** (age_days / AUTO_HALF_LIFE_DAYS)
                w_all += w
                if src == "ai_gen":
                    w_ai += w
            effective_ai_share = max(
                0.0,
                min(
                    1.0,
                    (w_ai + AUTO_AI_SHARE_PRIOR_SHOWS * ratio) / (w_all + AUTO_AI_SHARE_PRIOR_SHOWS),
                ),
            )
        # The ratio is the user's ceiling: the learned share may fall below it, never above.
        effective_ai_share = min(effective_ai_share, ratio)
        target = max(AUTO_MIN_COUNT, min(cap, int(round(predicted_daily_cycles * effective_ai_share))))

    phase_targets = allocate_phase_targets(target, phase_weights)
    queued = queued_by_phase or {}
    phase_deficits = {p: max(0, phase_targets[p] - int(queued.get(p, 0))) for p in PHASE_ORDER}
    already_queued = sum(min(phase_targets[p], int(queued.get(p, 0))) for p in PHASE_ORDER)
    to_draw = max(0, sum(phase_deficits.values()) - max(0, int(rejected_since)))

    return OvernightPrediction(
        target=target,
        to_draw=to_draw,
        already_queued=already_queued,
        phase_targets=phase_targets,
        phase_deficits=phase_deficits,
        phase_weights=phase_weights,
        history_days=history_days,
        predicted_daily_cycles=predicted_daily_cycles,
        effective_ai_share=effective_ai_share,
        cap=cap,
        used_fallback=used_fallback,
    )
