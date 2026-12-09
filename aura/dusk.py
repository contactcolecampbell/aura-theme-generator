"""When the light/dark switch happens, and how colours soften on both sides of it.

The sun says which side Aura *should* be on; the gate says which side it *is* on. The switch is
held (or brought forward) to a moment nobody is likely to mind: away, briefly idle, or watching a
fullscreen video. Before the switch the old palette moves part of the way toward the new one, and
afterwards the new palette starts soft and settles, so the one remaining step is smaller.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace

from aura.palette import AdaptivePalette, oklch_to_rgb255, rgb255_to_oklch

LEAD_S = 15 * 60  # may switch this long before the sun does; the old palette softens meanwhile
GRACE_S = 30 * 60  # after the sun, how long to wait for a quiet moment before switching anyway
BUSY_CAP_S = 2 * 3600  # ...unless the processor is busy, which waits this long
SETTLE_S = 15 * 60  # the new palette deepens from soft to normal over this long
EARLY_SLACK_S = 120  # recomputed sun times wobble a little
IDLE_S = 30  # no keyboard or mouse for this long counts as idle

FADE_MS = 15_000  # the T3 and wallpaper fade at the switch itself

# Largest OKLCH lightness move for backgrounds while softened.
LIGHT_DIM = 0.10
DARK_LIFT = 0.09

QUIET_MOMENTS = ("away", "resumed", "idle", "video")


@dataclass
class PolarityGate:
    """Which side (light/dark) Aura is showing, as opposed to where the sun is."""

    applied_dark: bool | None = None
    due_at: float | None = None  # when the sun changed while we still show the old side
    early_until: float | None = None  # switched ahead of the sun; hold until it catches up
    switched_at: float | None = None
    next_flip_at: float | None = None  # last known sun switch time, while it is ahead

    @classmethod
    def from_json(cls, text: str) -> "PolarityGate":
        try:
            data = json.loads(text)
            return cls(**{k: data.get(k) for k in cls.__dataclass_fields__})
        except (ValueError, TypeError, AttributeError):
            return cls()

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    def reset(self, is_dark: bool) -> None:
        """Follow the sun (or a manual light/dark choice) with nothing pending."""
        self.applied_dark = bool(is_dark)
        self.due_at = self.early_until = self.switched_at = self.next_flip_at = None

    def observe(self, now: float, sun_dark: bool, next_flip_at: float | None) -> None:
        if self.applied_dark is None:
            self.applied_dark = bool(sun_dark)
        if self.early_until is not None:
            if sun_dark == self.applied_dark or now >= self.early_until:
                self.early_until = None
            else:
                return
        if sun_dark == self.applied_dark:
            self.due_at = None
            self.next_flip_at = next_flip_at
        elif self.due_at is None:
            known = self.next_flip_at
            self.due_at = known if known is not None and known <= now else now

    def target(self, now: float) -> bool | None:
        """The side a switch would go to right now, or None when none is on the table."""
        if self.applied_dark is None or self.early_until is not None:
            return None
        if self.due_at is not None:
            return not self.applied_dark
        if self.next_flip_at is not None and 0 <= self.next_flip_at - now <= LEAD_S:
            return not self.applied_dark
        return None

    def should_switch(self, now: float, moment: str) -> bool:
        """`moment` is away, resumed, idle, video, game, busy or active."""
        if self.target(now) is None or moment == "game":
            return False
        if moment in QUIET_MOMENTS:
            return True
        if self.due_at is None:
            return False
        return now - self.due_at >= (BUSY_CAP_S if moment == "busy" else GRACE_S)

    def commit(self, now: float) -> bool:
        """Switch sides; returns the new `is_dark`."""
        target = self.target(now)
        if target is None:
            return bool(self.applied_dark)
        if self.due_at is None and self.next_flip_at is not None:
            self.early_until = self.next_flip_at + EARLY_SLACK_S
        self.applied_dark = target
        self.due_at = self.next_flip_at = None
        self.switched_at = now
        return target

    def soften_amount(self, now: float) -> float:
        """0 = normal palette, 1 = as soft as it gets."""
        if self.due_at is not None:
            return 1.0
        if self.early_until is None and self.next_flip_at is not None:
            until = self.next_flip_at - now
            if 0 <= until <= LEAD_S:
                return 1.0 - until / LEAD_S
        if self.switched_at is not None:
            # An early switch stays soft until the sun arrives, then settles.
            start = self.switched_at
            if self.early_until is not None:
                start = max(start, self.early_until - EARLY_SLACK_S)
            return max(0.0, min(1.0, 1.0 - (now - start) / SETTLE_S))
        return 0.0


def soften(palette: AdaptivePalette, amount: float) -> AdaptivePalette:
    """Dim a light palette's backgrounds, or lift a dark one's, by `amount` (0..1)."""
    amount = max(0.0, min(1.0, float(amount)))
    if amount <= 0.0:
        return palette
    delta = (DARK_LIFT if palette.is_dark else -LIGHT_DIM) * amount

    def shift(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
        lightness, chroma, hue = rgb255_to_oklch(rgb)
        return oklch_to_rgb255(max(0.0, min(1.0, lightness + delta)), chroma, hue)

    return replace(
        palette,
        window_bg=shift(palette.window_bg),
        view_bg=shift(palette.view_bg),
        header_bg=shift(palette.header_bg),
        overrides={
            key: shift(rgb) if key[1].startswith("Background") else rgb
            for key, rgb in palette.overrides.items()
        },
    )
