"""Drawing wallpapers on this computer: the drawing program (sd-cli) and its model files.

    aura-theme-generator local-ai              what this computer has
    aura-theme-generator local-ai install      fetch sd-cli for this graphics card and a model
    aura-theme-generator local-ai devices      the devices sd-cli can draw on
    aura-theme-generator local-ai use DEVICE   draw on that device (or `auto`)

sd-cli comes from stable-diffusion.cpp's own releases, which publish ready-made Linux builds:
Vulkan (any AMD, Intel or NVIDIA card with a Vulkan driver), ROCm (AMD), CUDA (NVIDIA) and
processor-only. One release is pinned here with the SHA-256 of each file, so what is installed is
exactly what was looked at. Nothing here needs root, and nothing is downloaded without a yes.

What has and has not been tried (2026-12-29): the Vulkan build was downloaded, checked, unpacked
and started on a clean Arch virtual machine, where it listed its devices and accepted every option
Aura passes. A real render on an AMD or Intel card has not been run: the only card Aura's local
models have drawn on is an NVIDIA RTX 5070 with a hand-built CUDA sd-cli.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from aura import gpu
from aura.ai_image import (
    DEFAULT_LOCAL_MODEL,
    LOCAL_BACKENDS,
    LOCAL_BUILD_FILE,
    LOCAL_MODELS,
    LocalBuild,
    local_build,
    local_model_status,
)
from aura.config import AuraConfig, load_config, save_config
from aura.paths import get_paths, share_dir

Printer = Callable[[str], None]

SDCPP_REPO = "leejet/stable-diffusion.cpp"
SDCPP_RELEASE = "master-1352-400a530"  # published 2026-12-27


@dataclass(frozen=True)
class ProgramBuild:
    backend: str
    asset: str
    sha256: str
    size_mb: float
    cards: str  # who it is for, in a few words

    @property
    def url(self) -> str:
        return f"https://github.com/{SDCPP_REPO}/releases/download/{SDCPP_RELEASE}/{self.asset}"


_ASSET = "sd-master-400a530-bin-Linux-Ubuntu-24.04-x86_64"
BUILDS: dict[str, ProgramBuild] = {
    "vulkan": ProgramBuild(
        "vulkan", f"{_ASSET}-vulkan.zip",
        "62a5d3f3913ec80cda499c2d2bd52e6d2e49eff6aa021dfbb2a5aa2bb8193d61", 40.7,
        "AMD, Intel and NVIDIA cards with a Vulkan driver",
    ),
    "rocm": ProgramBuild(
        "rocm", f"{_ASSET}-rocm-10.1.0.zip",
        "ad89be621224bf44ea556ea6d3601eb7bb8592992cd6c6e19e79f59440e47b2d", 128.8,
        "AMD cards with ROCm 10.1 installed",
    ),
    "cuda": ProgramBuild(
        "cuda", f"{_ASSET}-cuda12.zip",
        "371de58a09cde25469771796e8d7fdd49d81d902bd8c722ec7bf110aa2abb4ef", 1110.1,
        "NVIDIA cards (CUDA 12)",
    ),
    "cpu": ProgramBuild(
        "cpu", f"{_ASSET}.zip",
        "d4ea6a1a1e3d98ae55efb136ea62c1e86406547896766fc14dd75cc75e9393dd", 35.5,
        "no graphics card: the processor, slowly",
    ),
}
assert set(BUILDS) == set(LOCAL_BACKENDS)

# Download sizes, from scripts/setup-local-model.sh.
MODEL_SIZES_GB = {"z-image-turbo": 7.9, "krea2-turbo": 15.0, "ernie-image-turbo": 12.7}

# Vulkan driver files per card maker, and the Arch package that brings them.
VULKAN_DRIVERS = {
    "amd": (("radeon_icd",), "vulkan-radeon"),
    "intel": (("intel_icd", "intel_hasvk_icd"), "vulkan-intel"),
    "nvidia": (("nvidia_icd", "nouveau_icd"), "nvidia-utils"),
}
VULKAN_ICD_DIRS = (Path("/usr/share/vulkan/icd.d"), Path("/etc/vulkan/icd.d"))
LIBRARY_DIRS = (Path("/usr/lib"), Path("/usr/lib64"), Path("/usr/lib/x86_64-linux-gnu"), Path("/lib64"))


# --------------------------------------------------------------------------------------------
# what this computer has
# --------------------------------------------------------------------------------------------


def recommended_backend(gpus: Sequence[gpu.Gpu]) -> str | None:
    """Vulkan for any card we know: it is the one build that runs on all three makers.

    (An NVIDIA owner can ask for the CUDA build, which is faster and 1.1 GB.) None when there
    is no AMD, Intel or NVIDIA card at all.
    """
    return "vulkan" if gpus else None


def vulkan_problems(
    gpus: Sequence[gpu.Gpu],
    *,
    library_dirs: Sequence[Path] = LIBRARY_DIRS,
    icd_dirs: Sequence[Path] = VULKAN_ICD_DIRS,
) -> list[str]:
    """What is missing for the Vulkan build to see these cards (empty when nothing is)."""
    problems: list[str] = []
    if not any((folder / "libvulkan.so.1").exists() for folder in library_dirs):
        problems.append("The Vulkan loader (libvulkan.so.1) is missing: install vulkan-icd-loader.")
    installed: set[str] = set()
    for folder in icd_dirs:
        try:
            installed.update(entry.name for entry in folder.iterdir())
        except OSError:
            continue
    for vendor in dict.fromkeys(g.vendor for g in gpus):
        prefixes, package = VULKAN_DRIVERS[vendor]
        if not any(name.startswith(prefixes) for name in installed):
            problems.append(
                f"No Vulkan driver for the {gpu.VENDOR_NAMES[vendor]} card was found: "
                f"install {package} (its name on Arch; other systems call it something similar)."
            )
    return problems


def list_devices(
    sd_binary: Path, run: Callable[..., subprocess.CompletedProcess] = subprocess.run
) -> list[tuple[str, str]] | None:
    """(name, description) for each device `sd-cli --list-devices` prints; None if it cannot run.

    sd-cli prints one `name<TAB>description` line per device, between its own log lines.
    """
    try:
        done = run(
            [str(sd_binary), "--list-devices"], capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    devices = []
    for line in (done.stdout or "").splitlines():
        name, tab, description = line.partition("\t")
        if tab and name.strip() and " " not in name.strip():
            devices.append((name.strip(), description.strip()))
    return devices


def local_dir(config: AuraConfig) -> Path:
    return Path(os.path.expanduser(config.local_ai_dir))


def read_config() -> AuraConfig:
    """The settings, without creating the file when there is none.

    `setup` takes a missing settings file to mean "first time, ask the questions", so looking
    at this computer with `doctor` or `local-ai` must not leave one behind.
    """
    path = get_paths().config_file
    return load_config(path) if path.exists() else AuraConfig()


def status_lines(config: AuraConfig, gpus: Sequence[gpu.Gpu] | None = None) -> list[str]:
    """What `local-ai` prints: cards, the drawing program, the models, whether it is switched on."""
    gpus = gpu.detect_gpus() if gpus is None else gpus
    base = local_dir(config)
    sd_binary, model_dir = base / "bin" / "sd-cli", base / "models"
    lines = []
    if gpus:
        lines.append("Graphics cards:  " + ", ".join(g.label for g in gpus))
    else:
        lines.append("Graphics cards:  no AMD, Intel or NVIDIA card found")
    if sd_binary.is_file() and os.access(sd_binary, os.X_OK):
        build = local_build(sd_binary)
        if (sd_binary.parent / LOCAL_BUILD_FILE).exists():
            kind = f"{build.backend} build from stable-diffusion.cpp {build.release or 'release'}"
        else:
            kind = "your own build (treated as CUDA)"
        lines.append(f"Drawing program: installed, {kind}")
        lines.append(f"Draws on:        {build.device or 'chosen by sd-cli'}")
    else:
        backend = recommended_backend(gpus)
        hint = f"the {backend} build fits this computer" if backend else "only the slow processor build would run"
        lines.append(f"Drawing program: not installed ({hint})")
    for key, model in LOCAL_MODELS.items():
        missing = [name for name in model.files.values() if not (model_dir / name).is_file()]
        state = "downloaded" if not missing else f"not downloaded ({MODEL_SIZES_GB[key]:g} GB)"
        lines.append(f"Model {model.label + ':':20s}{state}")
    ready = local_model_status(model_dir, sd_binary, config.local_ai_model)["installed"]
    if config.ai_wallpapers_enabled and config.local_ai_enabled:
        lines.append("AI wallpapers:   on" + ("" if ready else ", but the chosen model is not ready"))
    else:
        lines.append("AI wallpapers:   off")
    lines.append(f"Folder:          {base}")
    return lines


def doctor_lines(config: AuraConfig, program: str) -> list[tuple[str, str]]:
    """(name, detail) rows for `doctor`: purely informational, drawing locally is optional."""
    gpus = gpu.detect_gpus()
    sd_binary = local_dir(config) / "bin" / "sd-cli"
    cards = ", ".join(g.label for g in gpus) or "no AMD, Intel or NVIDIA card found"
    if sd_binary.is_file():
        detail = f"drawing program installed ({local_build(sd_binary).backend})"
    else:
        detail = f"not set up (optional). To draw wallpapers on this computer: {program} local-ai install"
    return [("Graphics cards", cards), ("Local AI wallpapers", detail)]


# --------------------------------------------------------------------------------------------
# installing the drawing program
# --------------------------------------------------------------------------------------------


def download(url: str, target: Path, out: Printer = print, *, show_progress: bool | None = None) -> None:
    """Fetch `url` into `target`, with a figure that moves every half second on a terminal."""
    show = sys.stderr.isatty() if show_progress is None else show_progress
    request = urllib.request.Request(url, headers={"User-Agent": "aura-theme-generator"})
    with urllib.request.urlopen(request, timeout=60) as response, open(target, "wb") as fh:  # noqa: S310
        total = int(response.headers.get("Content-Length") or 0)
        done, last = 0, 0.0
        while True:
            chunk = response.read(1 << 16)
            if not chunk:
                break
            fh.write(chunk)
            done += len(chunk)
            now = time.monotonic()
            if show and now - last >= 0.5:
                last = now
                of = f" of {total / 1e6:.1f} MB" if total else " MB"
                sys.stderr.write(f"\r  {done / 1e6:.1f}{of}   ")
                sys.stderr.flush()
        if show:
            sys.stderr.write("\r" + " " * 40 + "\r")
            sys.stderr.flush()


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _wanted(name: str) -> bool:
    """Only the program, its libraries and its licence texts: plain names, no folders."""
    if "/" in name or "\\" in name or name.startswith("."):
        return False
    return name == "sd-cli" or ".so" in name or name.endswith(".txt")


def unpack_program(archive: Path, folder: Path) -> list[str]:
    """Unpack sd-cli and its libraries from a release zip into `folder`; returns the file names."""
    folder.mkdir(parents=True, exist_ok=True)
    names: list[str] = []
    with zipfile.ZipFile(archive) as bundle:
        for member in bundle.infolist():
            if member.is_dir() or not _wanted(member.filename):
                continue
            target = folder / member.filename
            with bundle.open(member) as source, open(target, "wb") as fh:
                shutil.copyfileobj(source, fh)
            target.chmod(0o755 if member.filename == "sd-cli" or ".so" in member.filename else 0o644)
            names.append(member.filename)
    if "sd-cli" not in names:
        raise ValueError("the download has no sd-cli in it")
    return names


def write_build_note(bin_dir: Path, build: LocalBuild) -> None:
    note = {"backend": build.backend, "device": build.device, "release": build.release}
    (bin_dir / LOCAL_BUILD_FILE).write_text(json.dumps(note, indent=2) + "\n")


def install_program(
    backend: str,
    base: Path,
    *,
    reinstall: bool = False,
    out: Printer = print,
    fetch: Callable[[str, Path, Printer], None] = download,
) -> bool:
    """Put the ready-made sd-cli for `backend` into `base`/bin. True when sd-cli is there after.

    An sd-cli that is already there is left alone unless `reinstall` is set; then the old folder
    is kept beside the new one as bin.previous.
    """
    build = BUILDS[backend]
    bin_dir = base / "bin"
    sd_binary = bin_dir / "sd-cli"
    if sd_binary.is_file() and not reinstall:
        have = local_build(sd_binary)
        own = "" if (bin_dir / LOCAL_BUILD_FILE).exists() else ", your own build"
        out(f"Drawing program: already installed ({have.backend}{own}). Add --reinstall to replace it.")
        return True

    base.mkdir(parents=True, exist_ok=True)
    archive = base / (build.asset + ".part")
    fresh = base / "bin.new"
    try:
        out(f"Drawing program: downloading the {backend} build ({build.size_mb:g} MB) ...")
        fetch(build.url, archive, out)
        found = sha256_of(archive)
        if found != build.sha256:
            out("Drawing program: the download does not match its checksum, so it was thrown away.")
            out(f"    expected {build.sha256}")
            out(f"    got      {found}")
            return False
        if fresh.exists():
            shutil.rmtree(fresh)
        unpack_program(archive, fresh)
        write_build_note(fresh, LocalBuild(backend=backend, release=SDCPP_RELEASE))
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        out(f"Drawing program: could not be installed ({exc or type(exc).__name__}).")
        shutil.rmtree(fresh, ignore_errors=True)
        return False
    finally:
        archive.unlink(missing_ok=True)

    if bin_dir.exists():
        if any(bin_dir.iterdir()):
            previous = base / "bin.previous"
            shutil.rmtree(previous, ignore_errors=True)
            bin_dir.rename(previous)
            out(f"Drawing program: the one that was there is kept in {previous}")
        else:
            bin_dir.rmdir()
    fresh.rename(bin_dir)
    out(f"Drawing program: installed in {bin_dir}")
    return True


def report_devices(sd_binary: Path, backend: str, gpus: Sequence[gpu.Gpu], out: Printer = print) -> None:
    """Start the new sd-cli once and say which devices it sees."""
    devices = list_devices(sd_binary)
    if devices is None:
        out("Drawing program: it did not start. Run it yourself to see why:")
        out(f"    {sd_binary} --list-devices")
        return
    for name, description in devices:
        out(f"    {name}: {description}")
    if backend != "cpu" and all(name.lower().startswith("cpu") for name, _ in devices):
        out("It found no graphics card, so it would draw on the processor, which is slow.")
        if backend == "vulkan":
            for problem in vulkan_problems(gpus):
                out("    " + problem)


# --------------------------------------------------------------------------------------------
# models
# --------------------------------------------------------------------------------------------


def install_models(models: Sequence[str], base: Path, out: Printer = print) -> bool:
    """Download and verify model files with scripts/setup-local-model.sh (resumes, checks SHA-256)."""
    script = share_dir() / "scripts" / "setup-local-model.sh"
    if not script.is_file():
        out(f"Models: {script} is missing from this install.")
        return False
    env = {**os.environ, "AURA_LOCAL_AI_DIR": str(base)}
    try:
        done = subprocess.run(["bash", str(script), *models], env=env, check=False)
    except OSError as exc:
        out(f"Models: could not start the download ({exc}).")
        return False
    return done.returncode == 0


# --------------------------------------------------------------------------------------------
# the command
# --------------------------------------------------------------------------------------------


def _confirm(question: str, default: bool = True) -> bool:
    try:
        answer = input(f"{question} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    except EOFError:
        return default
    return default if not answer else answer in ("y", "yes")


def switch_on(model: str, out: Printer = print) -> None:
    """Turn AI wallpapers on with the local model, through the running service when there is one."""
    from aura import cli

    patch = {"ai_wallpapers_enabled": True, "local_ai_enabled": True, "local_ai_model": model}
    try:
        result = asyncio.run(cli._call_daemon("update_config", json.dumps(patch)))
        if isinstance(result, dict) and result.get("ok"):
            out("AI wallpapers: on. The first one is drawn when the computer is idle and plugged in.")
            return
    except Exception:
        pass  # the service is not running: write the settings file it will read
    paths = get_paths()
    if not paths.config_file.exists():
        out("AI wallpapers: not switched on yet, because Aura is not set up. Run `setup` first, then `ai on`.")
        return
    config = load_config(paths.config_file)
    config.apply_patch(patch)
    save_config(config, paths.config_file)
    out("AI wallpapers: on (takes effect when Aura next starts).")


def install(
    *,
    backend: str = "auto",
    models: Sequence[str] = (),
    program_only: bool = False,
    models_only: bool = False,
    reinstall: bool = False,
    assume_yes: bool = False,
    program: str = "aura-theme-generator",
    out: Printer = print,
    config: AuraConfig | None = None,
    gpus: Sequence[gpu.Gpu] | None = None,
    interactive: bool | None = None,
    confirm: Callable[[str], bool] = _confirm,
    fetch: Callable[[str, Path, Printer], None] = download,
    get_models: Callable[[Sequence[str], Path, Printer], bool] = install_models,
    devices: Callable[[Path, str, Sequence[gpu.Gpu], Printer], None] = report_devices,
    turn_on: Callable[[str, Printer], None] = switch_on,
) -> int:
    config = config or read_config()
    gpus = gpu.detect_gpus() if gpus is None else gpus
    interactive = sys.stdin.isatty() if interactive is None else interactive
    base = local_dir(config)
    sd_binary = base / "bin" / "sd-cli"
    models = list(models) or [DEFAULT_LOCAL_MODEL]

    out("Graphics cards: " + (", ".join(g.label for g in gpus) or "no AMD, Intel or NVIDIA card found"))
    want_program = not models_only and (reinstall or not sd_binary.is_file())
    if backend == "auto":
        backend = recommended_backend(gpus) or ""
        if want_program and not backend:
            out("There is no graphics card Aura knows how to draw on. The processor can do it, slowly")
            out(f"(many minutes a wallpaper): {program} local-ai install --backend cpu")
            return 1
    build = BUILDS.get(backend)

    model_dir = base / "models"
    missing = [
        key for key in models
        if any(not (model_dir / name).is_file() for name in LOCAL_MODELS[key].files.values())
    ]
    want_models = not program_only and bool(missing)
    if not want_program and not want_models:
        out("Everything asked for is already here.")
    else:
        out("To download:")
        if want_program and build:
            out(f"  the drawing program, {backend} build for {build.cards}: {build.size_mb:g} MB")
        for key in missing if want_models else []:
            out(f"  the {LOCAL_MODELS[key].label} model: {MODEL_SIZES_GB[key]:g} GB")
        out(f"  into {base}")
        if want_program and backend == "vulkan":
            for problem in vulkan_problems(gpus):
                out("Note: " + problem)
        if not assume_yes:
            if not interactive:
                out("Nothing was downloaded: run this in a terminal, or add --yes.")
                return 1
            if not confirm("Download now?"):
                out("Nothing was downloaded.")
                return 1

    ok = True
    if want_program and build:
        ok = install_program(backend, base, reinstall=reinstall, out=out, fetch=fetch)
        if ok:
            devices(sd_binary, backend, gpus, out)
    if ok and want_models:
        ok = get_models(missing, base, out)
        if not ok:
            out(f"Models: the download did not finish. Run `{program} local-ai install` again to carry on.")
    if not ok:
        return 1

    ready = local_model_status(model_dir, sd_binary, models[0])["installed"]
    if ready and not (config.ai_wallpapers_enabled and config.local_ai_enabled):
        if assume_yes or (interactive and confirm("Turn on AI wallpapers drawn on this computer?")):
            turn_on(models[0], out)
        else:
            out(f"AI wallpapers are off. Turn them on with `{program} ai on`.")
    elif not ready:
        out(f"Not ready to draw yet: `{program} local-ai` shows what is still missing.")
    return 0


def use_device(device: str, config: AuraConfig, out: Printer = print) -> int:
    """Remember which device sd-cli should draw on (`auto` lets it choose again)."""
    bin_dir = local_dir(config) / "bin"
    sd_binary = bin_dir / "sd-cli"
    if not sd_binary.is_file():
        out("The drawing program is not installed yet.")
        return 1
    wanted = "" if device.strip().lower() in ("", "auto") else device.strip()
    if wanted:
        known = list_devices(sd_binary)
        if known is not None and wanted not in [name for name, _ in known]:
            out(f"sd-cli does not list a device called {wanted}. It lists:")
            for name, description in known:
                out(f"    {name}: {description}")
            return 1
    build = local_build(sd_binary)
    write_build_note(bin_dir, LocalBuild(backend=build.backend, device=wanted, release=build.release))
    out(f"Draws on: {wanted or 'chosen by sd-cli'}")
    return 0


def command(args: object, program: str, out: Printer = print) -> int:
    """`local-ai` from the command line."""
    action = getattr(args, "action", None) or "status"
    config = read_config()
    if action == "status":
        for line in status_lines(config):
            out(line)
        return 0
    if action == "devices":
        sd_binary = local_dir(config) / "bin" / "sd-cli"
        devices = list_devices(sd_binary) if sd_binary.is_file() else None
        if devices is None:
            out(f"The drawing program is not installed or did not start. See `{program} local-ai`.")
            return 1
        for name, description in devices:
            out(f"{name}: {description}")
        return 0
    if action == "use":
        return use_device(getattr(args, "value", None) or "auto", config, out)
    if action == "install":
        return install(
            backend=getattr(args, "backend", None) or "auto",
            models=getattr(args, "model", None) or (),
            program_only=bool(getattr(args, "program_only", False)),
            models_only=bool(getattr(args, "models_only", False)),
            reinstall=bool(getattr(args, "reinstall", False)),
            assume_yes=bool(getattr(args, "yes", False)),
            program=program,
            out=out,
            config=config,
        )
    out(f"Unknown action: {action}")
    return 2
