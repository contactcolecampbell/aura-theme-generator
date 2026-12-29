"""Which graphics cards this computer has, and how busy they are.

Aura draws wallpapers with a local model only when the computer is mostly idle, so it needs to
ask every kind of card "are you working right now?":

- NVIDIA (proprietary driver): `nvidia-smi`, in aura/ai_image.py where it has always been.
- AMD (amdgpu): the driver's own `gpu_busy_percent` file.
- Intel (i915, xe) and anything else with a kernel DRM driver: the per-program usage counters the
  kernel publishes in /proc/<pid>/fdinfo (the same numbers `nvtop` and `intel_gpu_top` show).
  Only this user's programs can be read, which is what matters for "is someone using the desktop".

The Intel path was measured on an Arrow Lake laptop (i915) on 2026-12-29: one scan of every
program took 11 ms. RC6 residency was tried first and rejected: with the screen on it reported
the card as never idle. The AMD and xe paths follow the kernel's documented formats and have
not been run on real hardware.
"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass
from pathlib import Path

PCI_DEVICES = Path("/sys/bus/pci/devices")
PROC = Path("/proc")

VENDORS = {"0x10de": "nvidia", "0x1002": "amd", "0x8086": "intel"}
VENDOR_NAMES = {"nvidia": "NVIDIA", "amd": "AMD", "intel": "Intel"}
# PCI classes: VGA controller, 3D controller (a laptop's second card), other display controller.
DISPLAY_CLASSES = ("0x0300", "0x0302", "0x0380")


@dataclass(frozen=True)
class Gpu:
    vendor: str  # nvidia | amd | intel
    address: str  # PCI address, e.g. 0000:00:02.0
    driver: str  # i915, xe, amdgpu, nvidia, nouveau ... or "" when no driver is loaded
    boot_vga: bool  # the card the firmware started the screen on
    suspended: bool  # powered down by runtime power management

    @property
    def label(self) -> str:
        name = VENDOR_NAMES.get(self.vendor, self.vendor)
        return f"{name} ({self.driver})" if self.driver else f"{name} (no driver loaded)"


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def detect_gpus(pci_root: Path = PCI_DEVICES) -> list[Gpu]:
    """Every NVIDIA, AMD and Intel graphics card on the PCI bus, in bus order."""
    try:
        devices = sorted(pci_root.iterdir())
    except OSError:
        return []
    found: list[Gpu] = []
    for dev in devices:
        vendor = VENDORS.get(_read(dev / "vendor").lower())
        if vendor is None or not _read(dev / "class").lower().startswith(DISPLAY_CLASSES):
            continue
        try:
            driver = os.path.basename(os.readlink(dev / "driver"))
        except OSError:
            driver = ""
        found.append(
            Gpu(
                vendor=vendor,
                address=dev.name,
                driver=driver,
                boot_vga=_read(dev / "boot_vga") == "1",
                suspended=_read(dev / "power" / "runtime_status").lower() == "suspended",
            )
        )
    return found


# --------------------------------------------------------------------------------------------
# how busy
# --------------------------------------------------------------------------------------------


def sysfs_busy_percent(gpu: Gpu, pci_root: Path = PCI_DEVICES) -> float | None:
    """amdgpu's own reading, 0-100 (None when the driver has no such file)."""
    text = _read(pci_root / gpu.address / "gpu_busy_percent")
    try:
        return float(text) if text else None
    except ValueError:
        return None


# One program's counters for one card: {"ns:render": 123, "capacity:video": 2, "cycles:rcs": 9,
# "total:rcs": 900}. i915 and amdgpu count engine time in ns; xe counts cycles against a total.
Counters = dict[str, int]


def drm_clients(proc_root: Path = PROC) -> dict[tuple[str, str], Counters]:
    """(PCI address, client id) -> counters, for every DRM client of the programs we may read.

    A client is one open handle on a card. Programs share and duplicate handles, so the same
    client shows up under many file descriptors; keying on its id counts it once.
    """
    clients: dict[tuple[str, str], Counters] = {}
    try:
        processes = [p for p in os.listdir(proc_root) if p.isdigit()]
    except OSError:
        return clients
    for pid in processes:
        base = os.path.join(proc_root, pid)
        try:
            fds = os.listdir(os.path.join(base, "fdinfo"))
        except OSError:
            continue  # another user's program, or it just exited
        for fd in fds:
            try:
                if not os.readlink(os.path.join(base, "fd", fd)).startswith("/dev/dri/"):
                    continue
                with open(os.path.join(base, "fdinfo", fd), encoding="ascii", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            address = client = ""
            counters: Counters = {}
            for line in text.splitlines():
                key, _, value = line.partition(":")
                key, value = key.strip(), value.strip()
                if key == "drm-pdev":
                    address = value
                elif key == "drm-client-id":
                    client = value
                elif key.startswith(("drm-engine-", "drm-cycles-", "drm-total-cycles-")):
                    number = value.split()[0] if value else ""
                    if not number.isdigit():
                        continue
                    if key.startswith("drm-engine-capacity-"):
                        counters["capacity:" + key[len("drm-engine-capacity-"):]] = int(number)
                    elif key.startswith("drm-engine-"):
                        counters["ns:" + key[len("drm-engine-"):]] = int(number)
                    elif key.startswith("drm-total-cycles-"):
                        counters["total:" + key[len("drm-total-cycles-"):]] = int(number)
                    else:
                        counters["cycles:" + key[len("drm-cycles-"):]] = int(number)
            if address and client:
                clients[(address, client)] = counters
    return clients


def busy_from_samples(
    before: dict[tuple[str, str], Counters],
    after: dict[tuple[str, str], Counters],
    seconds: float,
) -> dict[str, float]:
    """PCI address -> busiest engine's share of the time between two samples, 0-100."""
    engine_ns: dict[tuple[str, str], int] = {}
    capacity: dict[tuple[str, str], int] = {}
    cycles: dict[tuple[str, str], int] = {}
    total: dict[tuple[str, str], int] = {}
    addresses: set[str] = set()
    for (address, client), now in after.items():
        addresses.add(address)
        then = before.get((address, client))
        if then is None:
            continue  # opened between the samples: no baseline to compare with
        for key, value in now.items():
            kind, _, engine = key.partition(":")
            slot = (address, engine)
            if kind == "capacity":
                capacity[slot] = max(capacity.get(slot, 1), value)
            elif kind == "ns":
                engine_ns[slot] = engine_ns.get(slot, 0) + max(0, value - then.get(key, value))
            elif kind == "cycles":
                cycles[slot] = cycles.get(slot, 0) + max(0, value - then.get(key, value))
            elif kind == "total":
                # the engine's own clock: the same for every client, so keep the largest step
                total[slot] = max(total.get(slot, 0), max(0, value - then.get(key, value)))
    busy = {address: 0.0 for address in addresses}
    span_ns = max(1.0, seconds * 1e9)
    for (address, engine), ns in engine_ns.items():
        share = ns / (span_ns * max(1, capacity.get((address, engine), 1)))
        busy[address] = max(busy[address], min(100.0, 100.0 * share))
    for (address, engine), used in cycles.items():
        step = total.get((address, engine), 0)
        if step > 0:
            busy[address] = max(busy[address], min(100.0, 100.0 * used / step))
    return busy


async def busy_percents(
    gpus: list[Gpu],
    *,
    sample_s: float = 0.5,
    pci_root: Path = PCI_DEVICES,
    proc_root: Path = PROC,
) -> dict[str, float]:
    """PCI address -> how busy each card is now, 0-100. Cards that cannot be read are left out.

    A powered-down card counts as idle. NVIDIA's proprietary driver publishes neither source,
    so it is left out here (aura/ai_image.py asks nvidia-smi).
    """
    result: dict[str, float] = {}
    sampled: list[Gpu] = []
    for gpu in gpus:
        if gpu.suspended:
            result[gpu.address] = 0.0
            continue
        own = sysfs_busy_percent(gpu, pci_root)
        if own is not None:
            result[gpu.address] = own
        elif gpu.driver != "nvidia":
            sampled.append(gpu)
    if sampled:
        first_start = time.monotonic()
        before = await asyncio.to_thread(drm_clients, proc_root)
        first_end = time.monotonic()
        await asyncio.sleep(sample_s)
        second_start = time.monotonic()
        after = await asyncio.to_thread(drm_clients, proc_root)
        second_end = time.monotonic()
        # A scan takes a few ms and reads each program at a slightly different moment, so the
        # time between the samples is measured from the middle of one scan to the middle of the next.
        seconds = (second_start + second_end) / 2 - (first_start + first_end) / 2
        measured = busy_from_samples(before, after, max(seconds, 0.001))
        for gpu in sampled:
            if gpu.address in measured:
                result[gpu.address] = measured[gpu.address]
    return result


async def any_busy(
    threshold: float,
    vendors: set[str],
    *,
    sample_s: float = 0.5,
    pci_root: Path = PCI_DEVICES,
    proc_root: Path = PROC,
) -> bool:
    """True when a card from one of these makers is at or above `threshold` percent."""
    gpus = [g for g in detect_gpus(pci_root) if g.vendor in vendors]
    if not gpus:
        return False
    readings = await busy_percents(gpus, sample_s=sample_s, pci_root=pci_root, proc_root=proc_root)
    return any(value >= threshold for value in readings.values())
