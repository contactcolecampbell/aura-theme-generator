"""The questions `aura-theme-generator setup` asks the first time, and what each answer does.

Aura runs with no AI at all, so nothing here is required; the questions are about what a person
wants on top. A cloud model needs their own API key, a local one needs Ollama and a download of
several GB, and neither should happen without being asked. Setup never runs a root command: when
something has to be installed system-wide (Ollama), it prints the command instead.

Unattended runs (`--yes`, `--ai ...`, or no terminal) take the same paths without prompting.
"""

from __future__ import annotations

import getpass
import json
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from aura.config import AuraConfig

Printer = Callable[[str], None]

AI_CHOICES = ("none", "cloud", "local")
# (config name, shown name, where a key comes from)
CLOUD_PROVIDERS = (
    ("anthropic", "Anthropic (Claude)", "console.anthropic.com"),
    ("gemini", "Google (Gemini)", "aistudio.google.com, has a free tier"),
    ("openai", "OpenAI", "platform.openai.com"),
)
# Providers whose key can also draw wallpapers.
IMAGE_PROVIDERS = ("gemini", "openai")
DEFAULT_OLLAMA_MODEL = "qwen3.5:9b"
DEFAULT_OLLAMA_MODEL_SIZE = "6.6 GB"
DEFAULT_THEME = "mountains"


@dataclass
class Answers:
    ai: str = "none"  # none | cloud | local | keep (leave the AI settings as they are)
    provider: str = ""  # cloud only: anthropic | gemini | openai
    api_key: str = field(default="", repr=False)  # never printed
    ollama_model: str = DEFAULT_OLLAMA_MODEL
    pull_model: bool = False
    ai_wallpapers: bool | None = None  # None: not asked, leave the setting alone
    theme: str = ""  # empty keeps the current theme (a new install starts on mountains)
    add_to_panel: bool = True


@dataclass(frozen=True)
class OllamaState:
    installed: bool
    running: bool
    models: tuple[str, ...] = ()

    def has(self, model: str) -> bool:
        return model in self.models or f"{model}:latest" in self.models


def ollama_state(
    url: str,
    which: Callable[[str], str | None] = shutil.which,
    fetch: Callable[[str], bytes] | None = None,
) -> OllamaState:
    """Is Ollama installed, is its server answering, and which models has it downloaded."""

    def http_get(address: str) -> bytes:
        with urllib.request.urlopen(address, timeout=3) as response:  # noqa: S310 (localhost)
            return response.read()

    installed = bool(which("ollama"))
    try:
        data = json.loads((fetch or http_get)(url.rstrip("/") + "/api/tags"))
        models = tuple(str(m.get("name") or "") for m in data.get("models") or [] if m.get("name"))
        return OllamaState(installed=True, running=True, models=models)
    except (OSError, ValueError, urllib.error.URLError):
        return OllamaState(installed=installed, running=False)


def ollama_install_hint(os_release: Path = Path("/etc/os-release")) -> list[str]:
    """How to get Ollama on this distribution (setup itself never installs system packages)."""
    ids = ""
    try:
        for line in os_release.read_text(encoding="utf-8").splitlines():
            if line.startswith(("ID=", "ID_LIKE=")):
                ids += " " + line.split("=", 1)[1].strip('"').lower()
    except OSError:
        pass
    if "arch" in ids.split() or "cachyos" in ids.split():
        return [
            "sudo pacman -S ollama",
            "sudo systemctl enable --now ollama",
            "(for graphics-card speed install ollama-cuda for NVIDIA, or ollama-rocm / ollama-vulkan for AMD and Intel)",
        ]
    return ["See https://ollama.com/download for your distribution, then start its service."]


# --------------------------------------------------------------------------------------------
# asking
# --------------------------------------------------------------------------------------------


class Prompter:
    """Terminal questions. Tests replace `read` and `read_secret`."""

    def __init__(
        self,
        out: Printer = print,
        read: Callable[[str], str] = input,
        read_secret: Callable[[str], str] | None = None,
    ) -> None:
        self.out = out
        self.read = read
        self.read_secret = read_secret or (
            getpass.getpass if sys.stdin.isatty() else read
        )

    def _line(self, prompt: str) -> str:
        try:
            return self.read(prompt).strip()
        except EOFError:
            return ""

    def choice(self, options: Sequence[str], default: int = 1) -> int:
        """Numbered options; returns the 1-based pick. Enter takes the default."""
        for number, text in enumerate(options, 1):
            self.out(f"     {number}) {text}")
        for _ in range(3):
            answer = self._line(f"   Choice [{default}]: ")
            if not answer:
                return default
            if answer.isdigit() and 1 <= int(answer) <= len(options):
                return int(answer)
            self.out(f"   Type a number from 1 to {len(options)}.")
        return default

    def confirm(self, question: str, default: bool = True) -> bool:
        answer = self._line(f"   {question} [{'Y/n' if default else 'y/N'}]: ").lower()
        if not answer:
            return default
        return answer in ("y", "yes")

    def text(self, question: str, default: str = "") -> str:
        return self._line(f"   {question} [{default}]: ") or default

    def secret(self, question: str) -> str:
        try:
            return self.read_secret(f"   {question}: ").strip()
        except EOFError:
            return ""


def ask(
    prompter: Prompter,
    ollama: OllamaState,
    install_hint: Sequence[str],
    *,
    first_time: bool = True,
    ai_wallpapers_now: bool = False,
    model: str = DEFAULT_OLLAMA_MODEL,
) -> Answers:
    """Ask the setup questions. Every one has a default; Enter three times is 'photos only'.

    Asked again on an existing install (`--ask`), Enter keeps the theme and the AI-wallpaper
    choice the person already has.
    """
    out = prompter.out
    answers = Answers(ollama_model=model)
    # The size is only known for the model Aura recommends.
    size = f" ({DEFAULT_OLLAMA_MODEL_SIZE})" if model == DEFAULT_OLLAMA_MODEL else ""
    download = f"{DEFAULT_OLLAMA_MODEL_SIZE} download" if size else f"downloads {model}"

    out("")
    out("1. AI features")
    out("   Aura changes your wallpaper and colours without any AI. An AI model adds chat")
    out('   ("more snow, fewer people"), better picks, and a check that photos fit your theme.')
    out("")
    pick = prompter.choice(
        [
            "No AI: photos only (you can add it later)",
            "Cloud model: your own API key from Anthropic, Google or OpenAI",
            f"Local model: runs on this computer with Ollama (free, private, {download})",
        ],
        default=1,
    )
    answers.ai = AI_CHOICES[pick - 1]

    if answers.ai == "cloud":
        out("")
        out("   Which service?")
        index = prompter.choice([f"{name:20s} key from {source}" for _, name, source in CLOUD_PROVIDERS], default=2)
        answers.provider = CLOUD_PROVIDERS[index - 1][0]
        out("")
        out("   The key is kept in your KDE wallet, never in a file. If you have no wallet yet,")
        out("   KDE will ask you to create one.")
        answers.api_key = prompter.secret("Paste the API key (hidden; Enter to add it later in the widget)")
        if answers.provider in IMAGE_PROVIDERS:
            out("")
            out("   The same key can also draw some of your wallpapers (billed to your account;")
            out("   Gemini's free tier does not include pictures).")
            answers.ai_wallpapers = prompter.confirm("Let Aura draw AI wallpapers too?", default=ai_wallpapers_now)

    elif answers.ai == "local":
        out("")
        if not ollama.installed:
            out("   Ollama is not installed. Setup does not install system programs; run:")
            for line in install_hint:
                out(f"       {line}")
            if first_time:
                out("   and then `aura-theme-generator setup --ask` again. Carrying on with photos only.")
                answers.ai = "none"
            else:
                out("   and then `aura-theme-generator setup --ask` again. Your AI settings stay as they are.")
                answers.ai = "keep"
        elif not ollama.running:
            out("   Ollama is installed but not running. Start it with")
            out("       sudo systemctl enable --now ollama")
            out(f"   then download the model with `ollama pull {model}`.")
            out("   Aura is set to use it and will find it once it is up.")
        else:
            others = [m for m in ollama.models if m not in (model, f"{model}:latest")]
            if ollama.has(model):
                options = [f"{model} (already downloaded)"]
            else:
                options = [f"{model} (recommended; downloads{size.replace('(', '').replace(')', '')} now)"]
            options += [f"{name} (already downloaded)" for name in others[:8]]
            if len(options) > 1:
                out("   Which model?")
                index = prompter.choice(options, default=1)
            elif ollama.has(model):
                out(f"   Using {model}, which is already downloaded.")
                index = 1
            else:
                index = 1 if prompter.confirm(f"Download {model} now{size}?", default=True) else 0
            if index == 0:
                out(f"   Not downloaded. Run `ollama pull {model}` when you want it.")
            elif index == 1:
                answers.pull_model = not ollama.has(model)
            else:
                answers.ollama_model = others[index - 2]

    out("")
    if first_time:
        out("2. First theme")
        out('   What should your wallpapers show? A few words, like "misty forests" or')
        out('   "Tokyo streets at night". You can add more themes later.')
        theme = prompter.text("Theme", DEFAULT_THEME)
        answers.theme = "" if theme.lower() == DEFAULT_THEME else theme
    else:
        out("2. Theme")
        out('   A few words for a new theme, like "misty forests", or Enter to keep the one you have.')
        answers.theme = prompter.text("Theme", "keep current")
        if answers.theme.lower() == "keep current":
            answers.theme = ""

    out("")
    out("3. Panel")
    answers.add_to_panel = prompter.confirm("Add the Aura widget to your panel?", default=True)
    out("")
    return answers


def unattended(
    ai: str | None,
    provider: str | None,
    theme: str | None,
    ollama: OllamaState,
    model: str = DEFAULT_OLLAMA_MODEL,
) -> Answers:
    """Answers for a run without questions.

    With nothing chosen: a local model only when Ollama is running and already has it (so
    nothing is downloaded behind anyone's back), otherwise photos only.
    """
    answers = Answers(theme=(theme or "").strip(), ollama_model=model)
    if ai is None:
        answers.ai = "local" if ollama.running and ollama.has(model) else "none"
    else:
        answers.ai = ai
    if answers.ai == "cloud":
        answers.provider = provider or "gemini"
    return answers


# --------------------------------------------------------------------------------------------
# applying
# --------------------------------------------------------------------------------------------


def apply_to_config(answers: Answers, config: AuraConfig) -> AuraConfig:
    """Write the AI choice into the settings. Every path sets the text model explicitly.

    AI wallpapers are only changed when that was asked, or switched off by "photos only": a
    picture model somebody already set up is not turned off by choosing a different chat model.
    """
    if answers.ai == "cloud":
        config.llm_provider = answers.provider or "gemini"
        config.ollama_enabled = False
        if answers.ai_wallpapers is not None:
            config.ai_wallpapers_enabled = answers.ai_wallpapers
    elif answers.ai == "local":
        config.llm_provider = "ollama"
        config.ollama_enabled = True
        config.ollama_model = answers.ollama_model or DEFAULT_OLLAMA_MODEL
    elif answers.ai == "keep":
        pass
    else:
        # "auto" with Ollama off means: no model now, and a key added later in the widget is
        # picked up without touching this setting.
        config.llm_provider = "auto"
        config.ollama_enabled = False
        config.ai_wallpapers_enabled = False
    return config


def pull_model(model: str) -> bool:
    """`ollama pull`, with its own progress display on the terminal."""
    try:
        return subprocess.run(["ollama", "pull", model], check=False).returncode == 0
    except OSError:
        return False


def apply_extras(
    answers: Answers,
    out: Printer,
    *,
    save_key: Callable[[str, str], bool],
    pull: Callable[[str], bool] = pull_model,
) -> None:
    """The parts that are not settings: store the key, download the model."""
    if answers.ai == "cloud":
        name = next(shown for key, shown, _ in CLOUD_PROVIDERS if key == answers.provider)
        if answers.api_key:
            if save_key(answers.provider, answers.api_key):
                out(f"AI: {name}, key saved in your wallet")
            else:
                out(f"AI: {name}, but the key could not be saved (wallet closed or cancelled).")
                out("    Add it in the widget: right-click → Configure → API Keys.")
        else:
            out(f"AI: {name}, no key yet. Add it in the widget: right-click → Configure → API Keys.")
        if answers.ai_wallpapers:
            out("AI wallpapers: on")
    elif answers.ai == "local":
        if answers.pull_model:
            out(f"AI: downloading {answers.ollama_model} with Ollama ...")
            if pull(answers.ollama_model):
                out(f"AI: local model {answers.ollama_model} is ready")
            else:
                out(f"AI: the download did not finish. Run `ollama pull {answers.ollama_model}` to try again.")
        else:
            out(f"AI: local model {answers.ollama_model}")
    elif answers.ai == "keep":
        out("AI: unchanged")
    else:
        out("AI: off (photos only). Add a key or a local model any time in the widget's Configure page.")
