"""`local-ai`: a ready-made drawing program for AMD, Intel and NVIDIA cards, and its models."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from aura import cli, local_ai
from aura.ai_image import (
    LOCAL_BUILD_FILE,
    LOCAL_MODELS,
    LOCAL_TIMEOUT_SCALE,
    LocalBuild,
    local_build,
    local_generation_command,
)
from aura.config import AuraConfig
from aura.gpu import Gpu
from aura.paths import get_paths
from tests.test_install import HomeCase

INTEL = Gpu("intel", "0000:00:02.0", "i915", True, False)
AMD = Gpu("amd", "0000:03:00.0", "amdgpu", False, False)
NVIDIA = Gpu("nvidia", "0000:01:00.0", "nvidia", False, False)


def release_zip(folder: Path, *, with_program: bool = True) -> tuple[Path, str]:
    """A small stand-in for a stable-diffusion.cpp release zip, and its SHA-256."""
    archive = folder / "release.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        if with_program:
            bundle.writestr("sd-cli", "#!/bin/sh\nprintf 'CPU\\tTest processor\\n'\n")
        bundle.writestr("libstable-diffusion.so", "library")
        bundle.writestr("libggml.so.1", "library")
        bundle.writestr("ggml.txt", "licence")
        bundle.writestr("sd-server", "not wanted")
        bundle.writestr("start-server.sh", "not wanted")
        bundle.writestr("../escape.so", "must never be written outside the folder")
        bundle.writestr("sub/inner.so", "no folders either")
    return archive, hashlib.sha256(archive.read_bytes()).hexdigest()


class BuildNote(unittest.TestCase):
    def test_no_note_means_a_hand_built_cuda_program(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "bin" / "sd-cli"
            binary.parent.mkdir()
            self.assertEqual(local_build(binary), LocalBuild("cuda", "", ""))
            (binary.parent / LOCAL_BUILD_FILE).write_text("not json")
            self.assertEqual(local_build(binary).backend, "cuda")
            (binary.parent / LOCAL_BUILD_FILE).write_text('{"backend": "quantum"}')
            self.assertEqual(local_build(binary).backend, "cuda")

    def test_note_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            local_ai.write_build_note(folder, LocalBuild("vulkan", "Vulkan1", "master-1"))
            self.assertEqual(local_build(folder / "sd-cli"), LocalBuild("vulkan", "Vulkan1", "master-1"))


class CommandLinePerBuild(unittest.TestCase):
    def command(self, build: LocalBuild | None) -> list[str]:
        return local_generation_command(
            Path("/x/sd-cli"), Path("/m"), "a lake", Path("/o.png"), 1792, 1120, 7, build=build
        )

    def test_cuda_is_exactly_what_it_was(self) -> None:
        cuda = self.command(None)
        self.assertEqual(cuda, self.command(LocalBuild()))
        self.assertIn("--diffusion-fa", cuda)
        self.assertIn("--offload-to-cpu", cuda)
        self.assertNotIn("--backend", cuda)

    def test_other_builds_leave_attention_to_the_program(self) -> None:
        for backend in ("vulkan", "rocm", "cpu"):
            cmd = self.command(LocalBuild(backend=backend))
            self.assertNotIn("--diffusion-fa", cmd, backend)
            self.assertIn("--offload-to-cpu", cmd, backend)
            self.assertEqual(cmd[-2:], ["-o", "/o.png"])

    def test_a_chosen_device_is_passed_on(self) -> None:
        cmd = self.command(LocalBuild(backend="vulkan", device="Vulkan1"))
        self.assertEqual(cmd[cmd.index("--backend") + 1], "Vulkan1")

    def test_untried_builds_get_more_time(self) -> None:
        self.assertEqual(LOCAL_TIMEOUT_SCALE["cuda"], 1.0)
        self.assertTrue(all(LOCAL_TIMEOUT_SCALE[b] > 1.0 for b in ("vulkan", "rocm", "cpu")))


class WhatFits(unittest.TestCase):
    def test_vulkan_for_any_card_nothing_without_one(self) -> None:
        for cards in ([AMD], [INTEL], [NVIDIA], [INTEL, NVIDIA]):
            self.assertEqual(local_ai.recommended_backend(cards), "vulkan")
        self.assertIsNone(local_ai.recommended_backend([]))

    def test_every_build_is_pinned_with_a_checksum(self) -> None:
        for backend, build in local_ai.BUILDS.items():
            self.assertRegex(build.sha256, r"^[0-9a-f]{64}$", backend)
            self.assertTrue(build.url.startswith("https://github.com/leejet/stable-diffusion.cpp/releases/download/"))
            self.assertIn(local_ai.SDCPP_RELEASE, build.url)
        self.assertEqual(set(local_ai.MODEL_SIZES_GB), set(LOCAL_MODELS))

    def test_missing_vulkan_parts_are_named(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            libs, icd = Path(tmp) / "lib", Path(tmp) / "icd.d"
            libs.mkdir()
            icd.mkdir()
            problems = local_ai.vulkan_problems([AMD, INTEL], library_dirs=[libs], icd_dirs=[icd])
            self.assertEqual(len(problems), 3)
            self.assertIn("vulkan-icd-loader", problems[0])
            self.assertIn("vulkan-radeon", problems[1])
            self.assertIn("vulkan-intel", problems[2])
            (libs / "libvulkan.so.1").write_text("")
            (icd / "radeon_icd.x86_64.json").write_text("{}")
            (icd / "intel_hasvk_icd.x86_64.json").write_text("{}")
            self.assertEqual(local_ai.vulkan_problems([AMD, INTEL], library_dirs=[libs], icd_dirs=[icd]), [])
            self.assertIn("nvidia-utils", local_ai.vulkan_problems([NVIDIA], library_dirs=[libs], icd_dirs=[icd])[0])


class Devices(unittest.TestCase):
    def test_device_lines_are_picked_out_of_the_log(self) -> None:
        printed = (
            "load_backend: loaded Vulkan backend from /x/libggml-vulkan.so\n"
            "Vulkan0\tAMD Radeon RX 7800 XT (RADV NAVI32)\n"
            "Vulkan1\tIntel(R) Graphics (ARL)\n"
            "CPU\tIntel(R) Core(TM) Ultra 9 275HX\n"
            "a line with a tab\tbut spaces in the name\n"
        )
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout=printed, stderr=""))
        self.assertEqual(
            local_ai.list_devices(Path("/x/sd-cli"), run),
            [("Vulkan0", "AMD Radeon RX 7800 XT (RADV NAVI32)"), ("Vulkan1", "Intel(R) Graphics (ARL)"),
             ("CPU", "Intel(R) Core(TM) Ultra 9 275HX")],
        )
        self.assertEqual(run.call_args.args[0], ["/x/sd-cli", "--list-devices"])

    def test_a_program_that_will_not_start(self) -> None:
        self.assertIsNone(local_ai.list_devices(Path("/x/sd-cli"), mock.Mock(side_effect=OSError("no libvulkan"))))
        failed = mock.Mock(return_value=subprocess.CompletedProcess([], 127, stdout="", stderr="error"))
        self.assertIsNone(local_ai.list_devices(Path("/x/sd-cli"), failed))


class InstallingTheProgram(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.base = self.tmp / "local-model"
        self.archive, digest = release_zip(self.tmp)
        build = local_ai.ProgramBuild("vulkan", "test.zip", digest, 0.1, "test cards")
        patcher = mock.patch.dict(local_ai.BUILDS, {"vulkan": build})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.out: list[str] = []
        self.fetched: list[str] = []

    def fetch(self, url: str, target: Path, out: object) -> None:
        self.fetched.append(url)
        target.write_bytes(self.archive.read_bytes())

    def text(self) -> str:
        return "\n".join(self.out)

    def test_installs_the_program_its_libraries_and_a_note(self) -> None:
        self.assertTrue(local_ai.install_program("vulkan", self.base, out=self.out.append, fetch=self.fetch))
        bin_dir = self.base / "bin"
        self.assertEqual(
            sorted(p.name for p in bin_dir.iterdir()),
            [LOCAL_BUILD_FILE, "ggml.txt", "libggml.so.1", "libstable-diffusion.so", "sd-cli"],
        )
        self.assertTrue((bin_dir / "sd-cli").stat().st_mode & 0o100)
        self.assertEqual(local_build(bin_dir / "sd-cli"), LocalBuild("vulkan", "", local_ai.SDCPP_RELEASE))
        self.assertFalse((self.tmp / "escape.so").exists())
        self.assertFalse((self.base / "escape.so").exists())
        self.assertEqual([p.name for p in self.base.iterdir()], ["bin"])  # no leftovers
        self.assertEqual(self.fetched, [local_ai.BUILDS["vulkan"].url])
        self.assertEqual(local_ai.list_devices(bin_dir / "sd-cli"), [("CPU", "Test processor")])

    def test_wrong_checksum_installs_nothing(self) -> None:
        def tampered(url: str, target: Path, out: object) -> None:
            target.write_bytes(self.archive.read_bytes() + b"extra")

        self.assertFalse(local_ai.install_program("vulkan", self.base, out=self.out.append, fetch=tampered))
        self.assertIn("does not match its checksum", self.text())
        self.assertFalse((self.base / "bin").exists())
        self.assertEqual(list(self.base.iterdir()), [])

    def test_a_download_that_fails_leaves_nothing(self) -> None:
        def offline(url: str, target: Path, out: object) -> None:
            target.write_bytes(b"half")
            raise OSError("network is unreachable")

        self.assertFalse(local_ai.install_program("vulkan", self.base, out=self.out.append, fetch=offline))
        self.assertIn("network is unreachable", self.text())
        self.assertEqual(list(self.base.iterdir()), [])

    def test_a_zip_without_the_program_is_refused(self) -> None:
        archive, digest = release_zip(self.tmp, with_program=False)
        self.archive = archive
        with mock.patch.dict(local_ai.BUILDS, {"vulkan": local_ai.ProgramBuild("vulkan", "t.zip", digest, 0.1, "x")}):
            self.assertFalse(local_ai.install_program("vulkan", self.base, out=self.out.append, fetch=self.fetch))
        self.assertIn("no sd-cli", self.text())
        self.assertFalse((self.base / "bin").exists())

    def test_a_program_already_there_is_never_replaced_unasked(self) -> None:
        own = self.base / "bin" / "sd-cli"
        own.parent.mkdir(parents=True)
        own.write_text("built by hand with CUDA")
        self.assertTrue(local_ai.install_program("vulkan", self.base, out=self.out.append, fetch=self.fetch))
        self.assertEqual(self.fetched, [])
        self.assertEqual(own.read_text(), "built by hand with CUDA")
        self.assertIn("your own build", self.text())
        self.assertIn("--reinstall", self.text())

    def test_reinstall_keeps_the_old_one_beside_it(self) -> None:
        own = self.base / "bin" / "sd-cli"
        own.parent.mkdir(parents=True)
        own.write_text("built by hand with CUDA")
        self.assertTrue(
            local_ai.install_program("vulkan", self.base, reinstall=True, out=self.out.append, fetch=self.fetch)
        )
        self.assertEqual((self.base / "bin.previous" / "sd-cli").read_text(), "built by hand with CUDA")
        self.assertEqual(local_build(own).backend, "vulkan")

    def test_an_empty_bin_folder_is_simply_filled(self) -> None:
        (self.base / "bin").mkdir(parents=True)  # the model script makes it
        self.assertTrue(local_ai.install_program("vulkan", self.base, out=self.out.append, fetch=self.fetch))
        self.assertTrue((self.base / "bin" / "sd-cli").is_file())
        self.assertFalse((self.base / "bin.previous").exists())


class InstallCommand(HomeCase):
    def setUp(self) -> None:
        super().setUp()
        self.config = AuraConfig(local_ai_dir=str(self.home / "local-model"))
        self.base = self.home / "local-model"
        self.events: list[str] = []
        self.answers: list[bool] = []

    def put_program(self, backend: str | None = "vulkan") -> None:
        bin_dir = self.base / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / "sd-cli").write_text("#!/bin/sh\n")
        (bin_dir / "sd-cli").chmod(0o755)
        if backend:
            local_ai.write_build_note(bin_dir, LocalBuild(backend=backend))

    def put_model(self, key: str = "z-image-turbo") -> None:
        (self.base / "models").mkdir(parents=True, exist_ok=True)
        for name in LOCAL_MODELS[key].files.values():
            (self.base / "models" / name).write_text("weights")

    def run_install(self, *, cards=(AMD,), answers=(), **kwargs) -> int:
        self.answers = list(answers)
        asked = self.asked = []

        def confirm(question: str) -> bool:
            asked.append(question)
            return self.answers.pop(0) if self.answers else True

        def fetch(url: str, target: Path, out: object) -> None:  # stands in for install_program's download
            raise AssertionError("install() must go through install_program")

        def program(backend: str, base: Path, *, reinstall: bool, out, fetch) -> bool:
            self.events.append(f"program:{backend}")
            self.put_program(backend)
            return True

        def get_models(models, base: Path, out) -> bool:
            self.events.append("models:" + ",".join(models))
            for key in models:
                self.put_model(key)
            return True

        defaults = dict(
            config=self.config, gpus=list(cards), interactive=True, confirm=confirm, out=self.out.append,
            fetch=fetch, get_models=get_models,
            devices=lambda binary, backend, gpus, out: self.events.append("devices"),
            turn_on=lambda model, out: self.events.append(f"on:{model}"),
        )
        with mock.patch.object(local_ai, "install_program", side_effect=program):
            return local_ai.install(**{**defaults, **kwargs})

    def text(self) -> str:
        return "\n".join(self.out)

    def test_amd_card_gets_the_vulkan_build_and_the_light_model_after_a_yes(self) -> None:
        self.assertEqual(self.run_install(cards=[AMD]), 0)
        self.assertEqual(self.events, ["program:vulkan", "devices", "models:z-image-turbo", "on:z-image-turbo"])
        self.assertIn("Graphics cards: AMD (amdgpu)", self.text())
        self.assertIn("40.7 MB", self.text())
        self.assertIn("7.9 GB", self.text())
        self.assertEqual(self.asked, ["Download now?", "Turn on AI wallpapers drawn on this computer?"])

    def test_intel_card_gets_the_vulkan_build_too(self) -> None:
        self.assertEqual(self.run_install(cards=[INTEL], program_only=True), 0)
        self.assertEqual(self.events, ["program:vulkan", "devices"])
        self.assertIn("Not ready to draw yet", self.text())

    def test_no_is_no(self) -> None:
        self.assertEqual(self.run_install(answers=[False]), 1)
        self.assertEqual(self.events, [])
        self.assertIn("Nothing was downloaded.", self.text())

    def test_without_a_terminal_nothing_is_downloaded_unless_yes_is_given(self) -> None:
        self.assertEqual(self.run_install(interactive=False), 1)
        self.assertEqual(self.events, [])
        self.assertIn("--yes", self.text())
        self.assertEqual(self.run_install(interactive=False, assume_yes=True), 0)
        self.assertEqual(self.events, ["program:vulkan", "devices", "models:z-image-turbo", "on:z-image-turbo"])
        self.assertEqual(self.asked, [])

    def test_no_card_at_all_names_the_processor_build_instead_of_guessing(self) -> None:
        self.assertEqual(self.run_install(cards=[]), 1)
        self.assertEqual(self.events, [])
        self.assertIn("--backend cpu", self.text())
        self.assertEqual(self.run_install(cards=[], backend="cpu", program_only=True), 0)
        self.assertEqual(self.events, ["program:cpu", "devices"])

    def test_an_existing_program_is_kept_and_only_the_model_is_fetched(self) -> None:
        self.put_program(backend=None)  # hand-built, as on the machine Aura grew up on
        self.assertEqual(self.run_install(cards=[INTEL, NVIDIA]), 0)
        self.assertEqual(self.events, ["models:z-image-turbo", "on:z-image-turbo"])
        self.assertNotIn("40.7 MB", self.text())

    def test_nothing_to_do(self) -> None:
        self.put_program()
        self.put_model()
        self.config.ai_wallpapers_enabled = True
        self.assertEqual(self.run_install(), 0)
        self.assertEqual(self.events, [])
        self.assertEqual(self.asked, [])
        self.assertIn("already here", self.text())

    def test_other_models_and_models_only(self) -> None:
        self.put_program()
        self.assertEqual(self.run_install(models=["krea2-turbo", "ernie-image-turbo"], models_only=True), 0)
        self.assertEqual(self.events, ["models:krea2-turbo,ernie-image-turbo", "on:krea2-turbo"])
        self.assertIn("15 GB", self.text())
        self.assertIn("12.7 GB", self.text())

    def test_declining_to_switch_on_says_how(self) -> None:
        self.assertEqual(self.run_install(answers=[True, False], program="aura"), 0)
        self.assertNotIn("on:z-image-turbo", self.events)
        self.assertIn("`aura ai on`", self.text())

    def test_a_model_download_that_stops_can_be_run_again(self) -> None:
        self.assertEqual(self.run_install(get_models=lambda models, base, out: False), 1)
        self.assertIn("again to carry on", self.text())


class LookingDoesNotSetUp(HomeCase):
    def test_status_and_doctor_leave_no_settings_file(self) -> None:
        config = local_ai.read_config()
        lines = local_ai.status_lines(config, [INTEL, NVIDIA])
        rows = local_ai.doctor_lines(config, "aura-theme-generator")
        # setup asks its first-time questions only while there is no settings file
        self.assertFalse(get_paths().config_file.exists())
        text = "\n".join(lines)
        self.assertIn("Intel (i915), NVIDIA (nvidia)", text)
        self.assertIn("not installed (the vulkan build fits this computer)", text)
        self.assertIn("Z-Image Turbo:", text)
        self.assertIn("AI wallpapers:   off", text)
        self.assertIn("aura-theme-generator local-ai install", rows[1][1])

    def test_status_of_an_installed_program(self) -> None:
        config = AuraConfig(local_ai_dir=str(self.home / "lm"), ai_wallpapers_enabled=True)
        bin_dir = self.home / "lm" / "bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "sd-cli").write_text("#!/bin/sh\n")
        (bin_dir / "sd-cli").chmod(0o755)
        self.assertIn("your own build (treated as CUDA)", "\n".join(local_ai.status_lines(config, [NVIDIA])))
        local_ai.write_build_note(bin_dir, LocalBuild("vulkan", "Vulkan0", "master-1"))
        text = "\n".join(local_ai.status_lines(config, [AMD]))
        self.assertIn("vulkan build from stable-diffusion.cpp master-1", text)
        self.assertIn("Draws on:        Vulkan0", text)
        self.assertIn("on, but the chosen model is not ready", text)

    def test_switching_on_without_a_set_up_aura_creates_nothing(self) -> None:
        with mock.patch.object(cli, "_call_daemon", side_effect=OSError("no service")):
            local_ai.switch_on("z-image-turbo", self.out.append)
        self.assertFalse(get_paths().config_file.exists())
        self.assertIn("Run `setup` first", self.out[0])


class ChoosingADevice(HomeCase):
    def setUp(self) -> None:
        super().setUp()
        self.config = AuraConfig(local_ai_dir=str(self.home / "lm"))
        self.bin_dir = self.home / "lm" / "bin"

    def put_program(self) -> None:
        self.bin_dir.mkdir(parents=True)
        (self.bin_dir / "sd-cli").write_text("#!/bin/sh\nprintf 'Vulkan0\\tAMD Radeon\\nVulkan1\\tIntel Graphics\\nCPU\\tA processor\\n'\n")
        (self.bin_dir / "sd-cli").chmod(0o755)
        local_ai.write_build_note(self.bin_dir, LocalBuild("vulkan", "", "master-1"))

    def test_use_a_listed_device_then_auto(self) -> None:
        self.put_program()
        self.assertEqual(local_ai.use_device("Vulkan1", self.config, self.out.append), 0)
        self.assertEqual(local_build(self.bin_dir / "sd-cli"), LocalBuild("vulkan", "Vulkan1", "master-1"))
        self.assertEqual(local_ai.use_device("auto", self.config, self.out.append), 0)
        self.assertEqual(local_build(self.bin_dir / "sd-cli").device, "")

    def test_unknown_device_is_refused_with_the_list(self) -> None:
        self.put_program()
        self.assertEqual(local_ai.use_device("Vulkan7", self.config, self.out.append), 1)
        self.assertIn("Vulkan0: AMD Radeon", "\n".join(self.out))
        self.assertEqual(local_build(self.bin_dir / "sd-cli").device, "")

    def test_nothing_installed(self) -> None:
        self.assertEqual(local_ai.use_device("Vulkan0", self.config, self.out.append), 1)


class CommandLine(HomeCase):
    def test_local_ai_needs_no_service(self) -> None:
        with mock.patch.object(local_ai, "install", return_value=0) as install, \
                mock.patch.object(cli, "_call_daemon", side_effect=AssertionError("must not need the service")):
            code = cli.main(["local-ai", "install", "--backend", "rocm", "--model", "krea2-turbo", "--yes"])
        self.assertEqual(code, 0)
        kwargs = install.call_args.kwargs
        self.assertEqual(
            (kwargs["backend"], kwargs["models"], kwargs["assume_yes"], kwargs["program_only"]),
            ("rocm", ["krea2-turbo"], True, False),
        )
        self.assertFalse(get_paths().config_file.exists())

    def test_plain_local_ai_prints_the_status(self) -> None:
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            self.assertEqual(cli.main(["local-ai"]), 0)
        text = printed.getvalue()
        self.assertIn("Drawing program: not installed", text)
        self.assertIn("Folder:", text)



class WhatTheWidgetIsTold(unittest.TestCase):
    """Configure shows the command to type and the kind of program, from the service's status."""

    def status(self, data_dir_name: str, backend: str | None) -> dict:
        from aura.daemon import AuraDaemon

        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "AURA_CONFIG_DIR": str(Path(tmp) / "cfg"),
                "AURA_DATA_DIR": str(Path(tmp) / data_dir_name),
                "AURA_CACHE_DIR": str(Path(tmp) / "cache"),
                "AURA_COLOR_SCHEMES_DIR": str(Path(tmp) / "schemes"),
            }
            with mock.patch.dict("os.environ", env):
                daemon = AuraDaemon(get_paths())
                daemon.config.local_ai_dir = str(Path(tmp) / "lm")
                if backend:
                    bin_dir = Path(tmp) / "lm" / "bin"
                    bin_dir.mkdir(parents=True)
                    (bin_dir / "sd-cli").write_text("#!/bin/sh\n")
                    local_ai.write_build_note(bin_dir, LocalBuild(backend=backend))
                try:
                    return daemon.image_generation_status()
                finally:
                    daemon.db.close()

    def test_new_install_with_a_vulkan_program(self) -> None:
        status = self.status("aura-theme-generator", "vulkan")
        self.assertEqual(status["local_backend"], "vulkan")
        self.assertEqual(status["local_install_command"], "aura-theme-generator local-ai install")
        self.assertEqual(json.loads(json.dumps(status))["local_backend"], "vulkan")  # goes over the wire

    def test_older_install_keeps_its_short_command_and_nothing_installed_is_blank(self) -> None:
        status = self.status("aura", None)
        self.assertEqual(status["local_backend"], "")
        self.assertEqual(status["local_install_command"], "aura local-ai install")


if __name__ == "__main__":
    unittest.main()
