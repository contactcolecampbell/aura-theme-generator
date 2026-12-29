"""Finding graphics cards from every maker and asking each how busy it is."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aura import gpu
from aura.ai_image import _gpu_busy


def add_card(
    pci: Path,
    address: str,
    vendor: str,
    *,
    pci_class: str = "0x030000",
    driver: str = "",
    boot: bool = False,
    status: str = "active",
    busy: str | None = None,
) -> None:
    dev = pci / address
    (dev / "power").mkdir(parents=True)
    (dev / "vendor").write_text(vendor + "\n")
    (dev / "class").write_text(pci_class + "\n")
    (dev / "boot_vga").write_text("1\n" if boot else "0\n")
    (dev / "power" / "runtime_status").write_text(status + "\n")
    if driver:
        os.symlink(f"/sys/bus/pci/drivers/{driver}", dev / "driver")
    if busy is not None:
        (dev / "gpu_busy_percent").write_text(busy + "\n")


def add_client(proc: Path, pid: int, fd: int, lines: dict[str, str], *, target: str = "/dev/dri/renderD128") -> None:
    """One open file of one program, as /proc shows it."""
    base = proc / str(pid)
    (base / "fd").mkdir(parents=True, exist_ok=True)
    (base / "fdinfo").mkdir(parents=True, exist_ok=True)
    link = base / "fd" / str(fd)
    if link.is_symlink():
        link.unlink()
    os.symlink(target, link)
    (base / "fdinfo" / str(fd)).write_text(
        "pos:\t0\nflags:\t02\n" + "".join(f"{key}:\t{value}\n" for key, value in lines.items())
    )


class Detection(unittest.TestCase):
    def test_cards_from_each_maker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pci = Path(tmp)
            add_card(pci, "0000:00:02.0", "0x8086", driver="i915", boot=True)
            add_card(pci, "0000:01:00.0", "0x10de", pci_class="0x030200", driver="nvidia", status="suspended")
            add_card(pci, "0000:03:00.0", "0x1002", driver="amdgpu")
            add_card(pci, "0000:00:1f.3", "0x8086", pci_class="0x040300", driver="snd_hda_intel")  # audio
            add_card(pci, "0000:04:00.0", "0x1af4", driver="virtio-pci")  # a VM's display: not ours
            cards = gpu.detect_gpus(pci)
        self.assertEqual([c.vendor for c in cards], ["intel", "nvidia", "amd"])
        self.assertEqual([c.driver for c in cards], ["i915", "nvidia", "amdgpu"])
        self.assertTrue(cards[0].boot_vga)
        self.assertTrue(cards[1].suspended)
        self.assertEqual(cards[0].label, "Intel (i915)")
        self.assertEqual(cards[2].label, "AMD (amdgpu)")

    def test_card_without_a_driver_and_missing_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pci = Path(tmp)
            add_card(pci, "0000:03:00.0", "0x1002")
            self.assertEqual(gpu.detect_gpus(pci)[0].label, "AMD (no driver loaded)")
            self.assertEqual(gpu.detect_gpus(pci / "missing"), [])


class Counters(unittest.TestCase):
    def test_i915_engine_time_counts_each_client_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            card = {"drm-driver": "i915", "drm-pdev": "0000:00:02.0"}
            add_client(proc, 100, 5, {**card, "drm-client-id": "7", "drm-engine-render": "1000000000 ns",
                                      "drm-engine-video": "0 ns", "drm-engine-capacity-video": "2"})
            # the same client, seen again through a duplicated handle in another program
            add_client(proc, 200, 9, {**card, "drm-client-id": "7", "drm-engine-render": "1000000000 ns"})
            add_client(proc, 200, 3, {"x": "y"}, target="/home/someone/file.txt")  # not a graphics handle
            (proc / "self").mkdir()
            before = gpu.drm_clients(proc)
            self.assertEqual(list(before), [("0000:00:02.0", "7")])

            add_client(proc, 100, 5, {**card, "drm-client-id": "7", "drm-engine-render": "1400000000 ns",
                                      "drm-engine-video": "600000000 ns", "drm-engine-capacity-video": "2"})
            add_client(proc, 200, 9, {**card, "drm-client-id": "7", "drm-engine-render": "1400000000 ns"})
            after = gpu.drm_clients(proc)
        busy = gpu.busy_from_samples(before, after, 1.0)
        # render: 0.4 s of 1 s. video: 0.6 s over two engines = 30%. The busiest engine counts.
        self.assertAlmostEqual(busy["0000:00:02.0"], 40.0, places=3)

    def test_clients_add_up_and_new_ones_have_no_baseline(self) -> None:
        card = "0000:03:00.0"
        before = {(card, "1"): {"ns:gfx": 0}, (card, "2"): {"ns:gfx": 500}}
        after = {
            (card, "1"): {"ns:gfx": 200_000_000},
            (card, "2"): {"ns:gfx": 100_000_500},
            (card, "3"): {"ns:gfx": 900_000_000_000},  # opened in between
        }
        self.assertAlmostEqual(gpu.busy_from_samples(before, after, 1.0)[card], 30.0, places=3)

    def test_xe_cycles_against_the_engine_clock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            card = {"drm-driver": "xe", "drm-pdev": "0000:00:02.0", "drm-client-id": "4"}
            add_client(proc, 50, 4, {**card, "drm-cycles-rcs": "1000", "drm-total-cycles-rcs": "10000"})
            before = gpu.drm_clients(proc)
            add_client(proc, 50, 4, {**card, "drm-cycles-rcs": "1600", "drm-total-cycles-rcs": "12000"})
            after = gpu.drm_clients(proc)
        self.assertAlmostEqual(gpu.busy_from_samples(before, after, 0.5)["0000:00:02.0"], 30.0, places=3)

    def test_never_more_than_all_of_the_time(self) -> None:
        card = "0000:00:02.0"
        busy = gpu.busy_from_samples({(card, "1"): {"ns:render": 0}}, {(card, "1"): {"ns:render": 5_000_000_000}}, 1.0)
        self.assertEqual(busy[card], 100.0)

    def test_unreadable_proc(self) -> None:
        self.assertEqual(gpu.drm_clients(Path("/nonexistent-proc")), {})


class Busy(unittest.IsolatedAsyncioTestCase):
    async def test_amd_uses_the_drivers_own_figure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pci, proc = Path(tmp) / "pci", Path(tmp) / "proc"
            proc.mkdir()
            add_card(pci, "0000:03:00.0", "0x1002", driver="amdgpu", busy="73")
            cards = gpu.detect_gpus(pci)
            self.assertEqual(await gpu.busy_percents(cards, sample_s=0, pci_root=pci, proc_root=proc), {"0000:03:00.0": 73.0})
            self.assertTrue(await gpu.any_busy(25, {"amd"}, sample_s=0, pci_root=pci, proc_root=proc))
            self.assertFalse(await gpu.any_busy(80, {"amd"}, sample_s=0, pci_root=pci, proc_root=proc))
            self.assertFalse(await gpu.any_busy(25, {"intel"}, sample_s=0, pci_root=pci, proc_root=proc))

    async def test_a_powered_down_card_is_idle_and_nvidia_is_left_to_nvidia_smi(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pci, proc = Path(tmp) / "pci", Path(tmp) / "proc"
            proc.mkdir()
            add_card(pci, "0000:03:00.0", "0x1002", driver="amdgpu", busy="99", status="suspended")
            add_card(pci, "0000:01:00.0", "0x10de", driver="nvidia")
            readings = await gpu.busy_percents(gpu.detect_gpus(pci), sample_s=0, pci_root=pci, proc_root=proc)
        self.assertEqual(readings, {"0000:03:00.0": 0.0})

    async def test_intel_is_measured_from_the_programs_using_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pci, proc = Path(tmp) / "pci", Path(tmp) / "proc"
            add_card(pci, "0000:00:02.0", "0x8086", driver="i915", boot=True)
            card = {"drm-driver": "i915", "drm-pdev": "0000:00:02.0", "drm-client-id": "7"}
            add_client(proc, 100, 5, {**card, "drm-engine-render": "0 ns"})
            scans = iter([
                {("0000:00:02.0", "7"): {"ns:render": 0}},
                {("0000:00:02.0", "7"): {"ns:render": 10_000_000_000}},  # far more than the sample
            ])
            with patch("aura.gpu.drm_clients", side_effect=lambda root: next(scans)):
                self.assertTrue(await gpu.any_busy(25, {"intel"}, sample_s=0.01, pci_root=pci, proc_root=proc))
            # nothing using the card at all: idle
            self.assertFalse(await gpu.any_busy(25, {"intel"}, sample_s=0.01, pci_root=pci, proc_root=proc))


class WhichCardsAreAsked(unittest.TestCase):
    """The kind of sd-cli decides which makers' cards can hold a render back."""

    def ask(self, backend: str, *, nvidia: bool = False, others: bool = False) -> tuple[bool, list[set[str]]]:
        asked: list[set[str]] = []

        async def any_busy(threshold: float, vendors: set[str], **kw: object) -> bool:
            asked.append(set(vendors))
            return others

        with patch("aura.ai_image._nvidia_busy", new=AsyncMock(return_value=nvidia)) as smi, \
                patch("aura.ai_image.gpu.any_busy", new=any_busy):
            result = asyncio.run(_gpu_busy(25, backend))
            self.nvidia_asked = smi.await_count
        return result, asked

    def test_cuda_only_asks_nvidia(self) -> None:
        # unchanged from before other makers were supported: a busy Intel card does not hold it back
        self.assertEqual(self.ask("cuda", others=True), (False, []))
        self.assertEqual(self.nvidia_asked, 1)
        self.assertEqual(self.ask("cuda", nvidia=True), (True, []))

    def test_rocm_only_asks_amd(self) -> None:
        self.assertEqual(self.ask("rocm", nvidia=True, others=True), (True, [{"amd"}]))
        self.assertEqual(self.nvidia_asked, 0)
        self.assertEqual(self.ask("rocm", nvidia=True), (False, [{"amd"}]))

    def test_vulkan_asks_everyone(self) -> None:
        self.assertEqual(self.ask("vulkan", others=True), (True, [{"amd", "intel"}]))
        self.assertEqual(self.nvidia_asked, 1)
        self.assertEqual(self.ask("vulkan", nvidia=True), (True, []))
        self.assertEqual(self.ask("vulkan"), (False, [{"amd", "intel"}]))

    def test_processor_build_asks_nobody(self) -> None:
        self.assertEqual(self.ask("cpu", nvidia=True, others=True), (False, []))
        self.assertEqual(self.nvidia_asked, 0)


if __name__ == "__main__":
    unittest.main()
