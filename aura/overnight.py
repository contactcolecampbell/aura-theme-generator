"""When and what Aura draws overnight: a few full-size AI wallpapers while nobody uses the computer.

Big local renders take minutes (Krea 2 at a 2560x1600 screen's full size: about 3 min), so they run
in an overnight window (default 01:00-06:00 local time), only while the session is locked, on AC
power and with the computer otherwise idle. Each one is queued for a solar phase of the coming day;
the lock screen pauses rotation, so they are still unseen in the morning.
"""

from __future__ import annotations

from datetime import datetime, timedelta

OVERNIGHT_BATCH = "overnight"  # wallpapers.gen_batch for wallpapers drawn by the overnight batch
# Share of the night's renders per solar phase: day and night (the evening) are most of what is on
# screen; dawn and dusk last under an hour each.
PHASE_WEIGHTS: dict[str, float] = {"day": 0.4, "night": 0.4, "dusk": 0.1, "dawn": 0.1}
# Whether each phase's wallpaper is meant to be dark (as the prefetcher's pre-warm assumes).
PHASE_IS_DARK: dict[str, bool] = {"dawn": False, "day": False, "dusk": True, "night": True}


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


def pick_phase(queued: dict[str, int]) -> str:
    """The phase with the fewest unseen AI wallpapers queued for its share of the day."""
    return min(PHASE_WEIGHTS, key=lambda phase: (queued.get(phase, 0) + 1) / PHASE_WEIGHTS[phase])
