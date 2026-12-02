"""Sun-tracking solar scheduler backed by KDE NightTime D-Bus with NOAA fallback."""

from __future__ import annotations

import logging
import math
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

LOG = logging.getLogger(__name__)

SolarPhase = str  # "dawn" | "day" | "dusk" | "night"

PHASE_LUMA_RANGES: dict[str, tuple[float, float]] = {
    "day": (0.20, 0.85),
    "dawn": (0.04, 0.30),
    "dusk": (0.03, 0.28),
    "night": (0.008, 0.14),
}


def luma_matches_solar(
    mean_luma: float | None,
    p90_luma: float | None,
    solar_phase: str,
    is_dark: bool,
) -> bool:
    """Return True when image linear Rec. 709 luminance matches the current time of day."""
    if mean_luma is None:
        return True
    ml = float(mean_luma)
    p90 = float(p90_luma) if p90_luma is not None else None

    if solar_phase == "night":
        if ml > 0.19:
            return False
        if p90 is not None and p90 > 0.52 and ml > 0.14:
            return False
        return True

    if solar_phase in ("dusk", "dawn"):
        return 0.015 <= ml <= 0.48

    if solar_phase == "day":
        if ml < 0.13:
            return False
        if p90 is not None and p90 < 0.24:
            return False
        return True

    return 0.06 <= ml <= 0.45


@dataclass(frozen=True)
class SolarPeriod:
    """One day's twilight/day schedule in Unix milliseconds (matches org.kde.NightTime)."""

    noon_ms: int
    morning_start_ms: int
    morning_end_ms: int
    evening_start_ms: int
    evening_end_ms: int

    @property
    def sunrise_switch_s(self) -> float:
        """Midpoint of morning transition where Dark -> Light triggers."""
        return ((self.morning_start_ms + self.morning_end_ms) / 2.0) / 1000.0

    @property
    def sunset_switch_s(self) -> float:
        """Midpoint of evening transition where Light -> Dark triggers."""
        return ((self.evening_start_ms + self.evening_end_ms) / 2.0) / 1000.0


@dataclass(frozen=True)
class SolarState:
    """Evaluated solar state at a given instant."""

    phase: str
    is_dark: bool
    target_luma_range: tuple[float, float]
    next_transition_at: float | None
    next_transition_label: str
    source: str
    next_phase_at: float | None = None


def parse_nighttime_schedule(schedule_variant: Any) -> list[SolarPeriod]:
    """Parse the `(sv)` Schedule payload returned by org.kde.NightTime.Manager."""
    if not isinstance(schedule_variant, (tuple, list)) or len(schedule_variant) < 2:
        return []
    sched_type = schedule_variant[0]
    if sched_type != "dynamic":
        return []
    raw_entries = schedule_variant[1]
    if hasattr(raw_entries, "value"):
        raw_entries = raw_entries.value
    periods: list[SolarPeriod] = []
    for entry in raw_entries or []:
        if len(entry) >= 5:
            periods.append(
                SolarPeriod(
                    noon_ms=int(entry[0]),
                    morning_start_ms=int(entry[1]),
                    morning_end_ms=int(entry[2]),
                    evening_start_ms=int(entry[3]),
                    evening_end_ms=int(entry[4]),
                )
            )
    periods.sort(key=lambda p: p.noon_ms)
    return periods


def compute_noaa_schedule(
    lat: float,
    lon: float,
    ref_dt: datetime | None = None,
    days: int = 3,
    twilight_minutes: int = 30,
) -> list[SolarPeriod]:
    """Compute fallback solar periods using NOAA solar declination & hour-angle math."""
    base_dt = ref_dt or datetime.now().astimezone()
    local_tz = base_dt.tzinfo or timezone.utc
    periods: list[SolarPeriod] = []

    for offset in range(-1, days):
        day_dt = (base_dt + timedelta(days=offset)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        n_day = day_dt.timetuple().tm_yday
        lat_rad = math.radians(lat)

        # Fractional year (radians)
        gamma = (2.0 * math.pi / 365.0) * (n_day - 1)
        eq_time = 229.18 * (
            0.000075
            + 0.001868 * math.cos(gamma)
            - 0.032077 * math.sin(gamma)
            - 0.014615 * math.cos(2 * gamma)
            - 0.040849 * math.sin(2 * gamma)
        )
        decl = (
            0.006918
            - 0.399912 * math.cos(gamma)
            + 0.070257 * math.sin(gamma)
            - 0.006758 * math.cos(2 * gamma)
            + 0.000907 * math.sin(2 * gamma)
            - 0.002697 * math.cos(3 * gamma)
            + 0.00148 * math.sin(3 * gamma)
        )

        # Zenith 90.833 deg (geometric sunrise/sunset with atmospheric refraction)
        cos_ha = (
            math.cos(math.radians(90.833)) / (math.cos(lat_rad) * math.cos(decl))
            - math.tan(lat_rad) * math.tan(decl)
        )

        tz_offset_min = (day_dt.utcoffset() or timedelta(0)).total_seconds() / 60.0
        solar_noon_min = 720.0 - 4.0 * lon - eq_time + tz_offset_min
        midnight = day_dt.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=local_tz)
        noon_dt = midnight + timedelta(minutes=solar_noon_min)

        if cos_ha >= 1.0:
            # Polar night
            sunrise_dt = noon_dt - timedelta(minutes=30)
            sunset_dt = noon_dt + timedelta(minutes=30)
        elif cos_ha <= -1.0:
            # Midnight sun
            sunrise_dt = midnight + timedelta(minutes=30)
            sunset_dt = midnight + timedelta(hours=23, minutes=30)
        else:
            ha_deg = math.degrees(math.acos(cos_ha))
            sunrise_min = solar_noon_min - 4.0 * ha_deg
            sunset_min = solar_noon_min + 4.0 * ha_deg
            sunrise_dt = midnight + timedelta(minutes=sunrise_min)
            sunset_dt = midnight + timedelta(minutes=sunset_min)

        half_twi = timedelta(minutes=twilight_minutes / 2.0)
        periods.append(
            SolarPeriod(
                noon_ms=int(noon_dt.timestamp() * 1000),
                morning_start_ms=int((sunrise_dt - half_twi).timestamp() * 1000),
                morning_end_ms=int((sunrise_dt + half_twi).timestamp() * 1000),
                evening_start_ms=int((sunset_dt - half_twi).timestamp() * 1000),
                evening_end_ms=int((sunset_dt + half_twi).timestamp() * 1000),
            )
        )
    return periods


def _format_local_hhmm(ts_sec: float) -> str:
    return datetime.fromtimestamp(ts_sec).astimezone().strftime("%H:%M")


_ISO6709_RE = re.compile(
    r"^([+-])(\d{2})(\d{2})(\d{2})?([+-])(\d{3})(\d{2})(\d{2})?$"
)


def _parse_iso6709_coords(coord: str) -> tuple[float, float] | None:
    """Parse ISO 6709 `+DDMM-DDDMM` or `+DDMMSS-DDDMMSS` zone1970.tab coordinates."""
    m = _ISO6709_RE.match(coord.strip())
    if not m:
        return None
    lat_sign = -1.0 if m.group(1) == "-" else 1.0
    lat_deg = int(m.group(2))
    lat_min = int(m.group(3))
    lat_sec = int(m.group(4) or 0)
    lon_sign = -1.0 if m.group(5) == "-" else 1.0
    lon_deg = int(m.group(6))
    lon_min = int(m.group(7))
    lon_sec = int(m.group(8) or 0)
    lat = round(lat_sign * (lat_deg + lat_min / 60.0 + lat_sec / 3600.0), 4)
    lon = round(lon_sign * (lon_deg + lon_min / 60.0 + lon_sec / 3600.0), 4)
    return lat, lon


def detect_timezone_coordinates() -> tuple[float, float] | None:
    """Resolve local system IANA timezone coordinates from `/usr/share/zoneinfo/zone1970.tab`."""
    tz_name = ""
    try:
        resolved = os.path.realpath("/etc/localtime")
        if "/zoneinfo/" in resolved:
            tz_name = resolved.split("/zoneinfo/", 1)[1].strip()
    except OSError:
        tz_name = ""
    if not tz_name:
        tz_file = Path("/etc/timezone")
        if tz_file.exists():
            try:
                tz_name = tz_file.read_text(encoding="utf-8").strip()
            except OSError:
                tz_name = ""
    if not tz_name:
        return None

    tab_path = Path("/usr/share/zoneinfo/zone1970.tab")
    if not tab_path.exists():
        return None
    try:
        for line in tab_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            parts = stripped.split("\t")
            if len(parts) >= 3 and parts[2].strip() == tz_name:
                coords = _parse_iso6709_coords(parts[1])
                if coords is not None:
                    return coords
    except OSError:
        return None
    return None


def resolve_fallback_coordinates(fallback_lat: float, fallback_lon: float) -> tuple[float, float]:
    """Use timezone coordinates when config still holds the untouched default coordinates."""
    if (round(float(fallback_lat), 2), round(float(fallback_lon), 2)) == (43.65, -79.38):
        detected = detect_timezone_coordinates()
        if detected is not None:
            return detected
    return float(fallback_lat), float(fallback_lon)


def is_dummy_nighttime_schedule(periods: list[SolarPeriod]) -> bool:
    """Detect KDE knighttimed's unconfigured 06:00/18:00 fallback (when geoclue/location is missing)."""
    if len(periods) < 2:
        return False
    for p in periods:
        morn_dt = datetime.fromtimestamp(p.morning_start_ms / 1000.0).astimezone()
        noon_dt = datetime.fromtimestamp(p.noon_ms / 1000.0).astimezone()
        eve_dt = datetime.fromtimestamp(p.evening_start_ms / 1000.0).astimezone()
        morn_sec = morn_dt.hour * 3600 + morn_dt.minute * 60 + morn_dt.second
        noon_sec = noon_dt.hour * 3600 + noon_dt.minute * 60 + noon_dt.second
        eve_sec = eve_dt.hour * 3600 + eve_dt.minute * 60 + eve_dt.second
        if (
            abs(morn_sec - 6 * 3600) > 60
            or abs(noon_sec - 12 * 3600) > 60
            or abs(eve_sec - 18 * 3600) > 60
        ):
            return False
    return True


def evaluate_solar_state(
    periods: list[SolarPeriod],
    *,
    now: float | None = None,
    solar_mode: str = "auto",
    source: str = "knighttimed",
) -> SolarState:
    """Evaluate solar phase, dark/light boolean, target luma, and next boundary."""
    ts = now if now is not None else time.time()
    now_ms = int(ts * 1000)

    if solar_mode == "light":
        return SolarState(
            phase="day",
            is_dark=False,
            target_luma_range=PHASE_LUMA_RANGES["day"],
            next_transition_at=None,
            next_transition_label="Manual Light",
            source="override",
        )
    if solar_mode == "dark":
        return SolarState(
            phase="night",
            is_dark=True,
            target_luma_range=PHASE_LUMA_RANGES["night"],
            next_transition_at=None,
            next_transition_label="Manual Dark",
            source="override",
        )

    if not periods:
        # Fallback defensive schedule anchored to local timezone coordinates
        lat, lon = resolve_fallback_coordinates(43.65, -79.38)
        periods = compute_noaa_schedule(lat, lon)

    # Find relevant period covering now_ms (from morning_start to next day's morning_start)
    current_period: SolarPeriod | None = None
    next_period: SolarPeriod | None = None

    for idx, period in enumerate(periods):
        next_p = periods[idx + 1] if idx + 1 < len(periods) else None
        upper_bound = (
            next_p.morning_start_ms
            if next_p is not None
            else period.evening_end_ms + 18 * 3600 * 1000
        )
        if period.morning_start_ms <= now_ms < upper_bound:
            current_period = period
            next_period = next_p
            break

    if current_period is None:
        if now_ms < periods[0].morning_start_ms:
            next_switch = periods[0].sunrise_switch_s
            return SolarState(
                phase="night",
                is_dark=True,
                target_luma_range=PHASE_LUMA_RANGES["night"],
                next_transition_at=next_switch,
                next_transition_label=f"Sunrise {_format_local_hhmm(next_switch)}",
                source=source,
                next_phase_at=periods[0].morning_start_ms / 1000.0,
            )
        current_period = periods[-1]

    p = current_period
    sunrise_mid_ms = (p.morning_start_ms + p.morning_end_ms) // 2
    sunset_mid_ms = (p.evening_start_ms + p.evening_end_ms) // 2

    if p.morning_start_ms <= now_ms < p.morning_end_ms:
        is_dark = now_ms < sunrise_mid_ms
        if is_dark:
            next_at = p.sunrise_switch_s
            label = f"Light {_format_local_hhmm(next_at)}"
        else:
            next_at = p.sunset_switch_s
            label = f"Sunset {_format_local_hhmm(next_at)}"
        return SolarState(
            phase="dawn",
            is_dark=is_dark,
            target_luma_range=(0.015, 0.17) if is_dark else PHASE_LUMA_RANGES["dawn"],
            next_transition_at=next_at,
            next_transition_label=label,
            source=source,
            next_phase_at=p.morning_end_ms / 1000.0,
        )

    if p.morning_end_ms <= now_ms < p.evening_start_ms:
        next_at = p.sunset_switch_s
        return SolarState(
            phase="day",
            is_dark=False,
            target_luma_range=PHASE_LUMA_RANGES["day"],
            next_transition_at=next_at,
            next_transition_label=f"Sunset {_format_local_hhmm(next_at)}",
            source=source,
            next_phase_at=p.evening_start_ms / 1000.0,
        )

    if p.evening_start_ms <= now_ms < p.evening_end_ms:
        is_dark = now_ms >= sunset_mid_ms
        if not is_dark:
            next_at = p.sunset_switch_s
            label = f"Dark {_format_local_hhmm(next_at)}"
        elif next_period is not None:
            next_at = next_period.sunrise_switch_s
            label = f"Sunrise {_format_local_hhmm(next_at)}"
        else:
            next_at = None
            label = "Night"
        return SolarState(
            phase="dusk",
            is_dark=is_dark,
            target_luma_range=(0.015, 0.17) if is_dark else PHASE_LUMA_RANGES["dusk"],
            next_transition_at=next_at,
            next_transition_label=label,
            source=source,
            next_phase_at=p.evening_end_ms / 1000.0,
        )

    # Night after evening_end_ms
    if next_period is not None:
        next_at = next_period.sunrise_switch_s
        label = f"Sunrise {_format_local_hhmm(next_at)}"
    else:
        next_at = None
        label = "Night"
    return SolarState(
        phase="night",
        is_dark=True,
        target_luma_range=PHASE_LUMA_RANGES["night"],
        next_transition_at=next_at,
        next_transition_label=label,
        source=source,
        next_phase_at=(next_period.morning_start_ms / 1000.0) if next_period is not None else None,
    )


class SolarTracker:
    """Async KDE NightTime D-Bus subscriber with transparent NOAA fallback."""

    def __init__(
        self,
        *,
        fallback_lat: float = 43.65,
        fallback_lon: float = -79.38,
        on_schedule_updated: Callable[[], None] | None = None,
    ) -> None:
        self.fallback_lat = fallback_lat
        self.fallback_lon = fallback_lon
        self._on_schedule_updated = on_schedule_updated
        self._periods: list[SolarPeriod] = []
        self._source: str = "noaa"
        self._last_noaa_coords: tuple[float, float] | None = None
        self._bus: Any = None
        self._mgr: Any = None
        self._cookie: int | None = None

    def _compute_noaa_periods(self) -> list[SolarPeriod]:
        lat, lon = resolve_fallback_coordinates(self.fallback_lat, self.fallback_lon)
        self._last_noaa_coords = (lat, lon)
        return compute_noaa_schedule(lat, lon)

    async def start(self) -> None:
        """Connect to org.kde.NightTime if available; otherwise populate NOAA fallback."""
        try:
            from dbus_fast.aio import MessageBus

            self._bus = await MessageBus().connect()
            intro = await self._bus.introspect(
                "org.kde.NightTime", "/org/kde/NightTime/Manager"
            )
            obj = self._bus.get_proxy_object(
                "org.kde.NightTime", "/org/kde/NightTime/Manager", intro
            )
            self._mgr = obj.get_interface("org.kde.NightTime.Manager")
            res = await self._mgr.call_subscribe({})
            if "Cookie" in res:
                self._cookie = int(res["Cookie"].value)
            if "Schedule" in res:
                parsed = parse_nighttime_schedule(res["Schedule"].value)
                if parsed and not is_dummy_nighttime_schedule(parsed):
                    self._periods = parsed
                    self._source = "knighttimed"
                elif parsed:
                    LOG.info(
                        "Ignoring unconfigured 06:00/18:00 knighttimed fallback; using NOAA solar schedule"
                    )
            self._mgr.on_refreshed(self._handle_refreshed)
        except Exception as exc:
            LOG.info("Using NOAA solar fallback (org.kde.NightTime unavailable: %s)", exc)

        if not self._periods:
            self._periods = self._compute_noaa_periods()
            self._source = "noaa"

    def _handle_refreshed(self, data: dict[str, Any]) -> None:
        sched = data.get("Schedule")
        if sched is not None:
            raw = sched.value if hasattr(sched, "value") else sched
            parsed = parse_nighttime_schedule(raw)
            if parsed and not is_dummy_nighttime_schedule(parsed):
                self._periods = parsed
                self._source = "knighttimed"
                if self._on_schedule_updated is not None:
                    self._on_schedule_updated()
            elif parsed and self._source != "noaa":
                LOG.info(
                    "Ignoring unconfigured 06:00/18:00 knighttimed fallback; using NOAA solar schedule"
                )
                self._periods = self._compute_noaa_periods()
                self._source = "noaa"
                if self._on_schedule_updated is not None:
                    self._on_schedule_updated()

    async def stop(self) -> None:
        """Unsubscribe cleanly from org.kde.NightTime."""
        if self._mgr is not None and self._cookie is not None:
            try:
                await self._mgr.call_unsubscribe(self._cookie)
            except Exception:
                pass
        if self._bus is not None:
            try:
                self._bus.disconnect()
            except Exception:
                pass
        self._cookie = None
        self._mgr = None
        self._bus = None

    def current_state(
        self, *, solar_mode: str = "auto", now: float | None = None
    ) -> SolarState:
        """Evaluate current solar phase and next dark/light switch time."""
        current_coords = resolve_fallback_coordinates(self.fallback_lat, self.fallback_lon)
        if self._source == "noaa" and (
            not self._periods
            or self._last_noaa_coords != current_coords
            or (now or time.time()) * 1000 > self._periods[-1].evening_end_ms
        ):
            self._periods = self._compute_noaa_periods()
        return evaluate_solar_state(
            self._periods, now=now, solar_mode=solar_mode, source=self._source
        )
