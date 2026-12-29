"""The first-time questions of `aura-theme-generator setup` and what each answer does."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from aura import install
from aura import setup_questions as q
from aura.config import AuraConfig, load_config
from aura.paths import get_paths
from tests.test_install import HomeCase

NO_OLLAMA = q.OllamaState(installed=False, running=False)
STOPPED = q.OllamaState(installed=True, running=False)
EMPTY = q.OllamaState(installed=True, running=True)
WITH_DEFAULT = q.OllamaState(installed=True, running=True, models=(q.DEFAULT_OLLAMA_MODEL, "gemma4:26b"))
WITH_OTHERS = q.OllamaState(installed=True, running=True, models=("gemma4:26b", "llama4:8b"))
ARCH_HINT = ["sudo pacman -S ollama", "sudo systemctl enable --now ollama"]


class Scripted:
    """Typed answers, in order. Running out of answers means Enter."""

    def __init__(self, *lines: str) -> None:
        self.lines = list(lines)
        self.shown: list[str] = []
        self.prompts: list[str] = []
        self.secret_prompts: list[str] = []

    def prompter(self) -> q.Prompter:
        def read(prompt: str) -> str:
            self.prompts.append(prompt)
            return self.lines.pop(0) if self.lines else ""

        def read_secret(prompt: str) -> str:
            self.secret_prompts.append(prompt)
            return read(prompt)

        return q.Prompter(out=self.shown.append, read=read, read_secret=read_secret)

    def text(self) -> str:
        return "\n".join(self.shown)


class Asking(unittest.TestCase):
    def ask(self, *lines: str, ollama: q.OllamaState = NO_OLLAMA):
        script = Scripted(*lines)
        return q.ask(script.prompter(), ollama, ARCH_HINT), script

    def test_enter_three_times_is_photos_only(self) -> None:
        answers, script = self.ask()
        self.assertEqual((answers.ai, answers.theme, answers.add_to_panel), ("none", "", True))
        self.assertEqual(len(script.prompts), 3)
        self.assertEqual(script.secret_prompts, [])

    def test_cloud_with_a_key(self) -> None:
        answers, script = self.ask("2", "1", "sk-test-123", "misty forests", "n")
        self.assertEqual(answers.ai, "cloud")
        self.assertEqual(answers.provider, "anthropic")
        self.assertEqual(answers.api_key, "sk-test-123")
        self.assertIsNone(answers.ai_wallpapers)  # Claude's key cannot draw: not even asked
        self.assertEqual(answers.theme, "misty forests")
        self.assertFalse(answers.add_to_panel)
        self.assertEqual(len(script.secret_prompts), 1)
        self.assertNotIn("sk-test-123", script.text())
        self.assertNotIn("sk-test-123", repr(answers))
        self.assertIn("KDE wallet", script.text())

    def test_cloud_default_service_is_gemini_and_offers_ai_wallpapers(self) -> None:
        answers, script = self.ask("2", "", "", "y")
        self.assertEqual(answers.provider, "gemini")
        self.assertEqual(answers.api_key, "")
        self.assertTrue(answers.ai_wallpapers)
        self.assertIn("billed to your account", script.text())

    def test_ai_wallpapers_default_to_off(self) -> None:
        answers, _ = self.ask("2", "3", "key")
        self.assertEqual(answers.provider, "openai")
        self.assertFalse(answers.ai_wallpapers)

    def test_local_without_ollama_prints_the_command_and_carries_on_without_ai(self) -> None:
        answers, script = self.ask("3")
        self.assertEqual(answers.ai, "none")
        self.assertFalse(answers.pull_model)
        self.assertIn("sudo pacman -S ollama", script.text())
        self.assertIn("does not install system programs", script.text())
        self.assertIn("setup --ask", script.text())

    def test_asked_again_without_ollama_leaves_the_ai_settings_alone(self) -> None:
        script = Scripted("3")
        answers = q.ask(script.prompter(), NO_OLLAMA, ARCH_HINT, first_time=False)
        self.assertEqual(answers.ai, "keep")
        self.assertIn("stay as they are", script.text())
        had = AuraConfig(llm_provider="gemini", ollama_enabled=False, ai_wallpapers_enabled=True)
        kept = q.apply_to_config(answers, had)
        self.assertEqual((kept.llm_provider, kept.ollama_enabled, kept.ai_wallpapers_enabled), ("gemini", False, True))
        out: list[str] = []
        q.apply_extras(answers, out.append, save_key=lambda *a: self.fail("no key to save"), pull=lambda m: self.fail("no download"))
        self.assertEqual(out, ["AI: unchanged"])

    def test_local_with_ollama_stopped_is_set_but_downloads_nothing(self) -> None:
        answers, script = self.ask("3", ollama=STOPPED)
        self.assertEqual(answers.ai, "local")
        self.assertFalse(answers.pull_model)
        self.assertIn("systemctl enable --now ollama", script.text())

    def test_local_asks_before_downloading(self) -> None:
        answers, script = self.ask("3", "", ollama=EMPTY)
        self.assertEqual((answers.ai, answers.ollama_model, answers.pull_model), ("local", q.DEFAULT_OLLAMA_MODEL, True))
        self.assertIn("6.6 GB", "\n".join(script.prompts))

    def test_local_download_declined(self) -> None:
        answers, script = self.ask("3", "n", ollama=EMPTY)
        self.assertEqual(answers.ai, "local")
        self.assertFalse(answers.pull_model)
        self.assertIn("ollama pull", script.text())

    def test_local_model_already_there_is_not_downloaded_again(self) -> None:
        answers, script = self.ask("3", "", ollama=WITH_DEFAULT)
        self.assertEqual(answers.ollama_model, q.DEFAULT_OLLAMA_MODEL)
        self.assertFalse(answers.pull_model)
        self.assertIn("already downloaded", script.text())

    def test_local_can_use_a_model_already_downloaded(self) -> None:
        answers, _ = self.ask("3", "3", ollama=WITH_OTHERS)
        self.assertEqual(answers.ollama_model, "llama4:8b")
        self.assertFalse(answers.pull_model)
        answers, _ = self.ask("3", "1", ollama=WITH_OTHERS)
        self.assertEqual(answers.ollama_model, q.DEFAULT_OLLAMA_MODEL)
        self.assertTrue(answers.pull_model)

    def test_another_model_can_be_named(self) -> None:
        script = Scripted("3", "")
        answers = q.ask(script.prompter(), EMPTY, ARCH_HINT, model="tiny:1b")
        self.assertEqual((answers.ai, answers.ollama_model, answers.pull_model), ("local", "tiny:1b", True))
        self.assertIn("Download tiny:1b now?", "\n".join(script.prompts))
        self.assertNotIn("6.6 GB", script.text() + "\n".join(script.prompts))  # size unknown: not claimed
        have = q.OllamaState(installed=True, running=True, models=("tiny:1b",))
        script = Scripted("3")
        answers = q.ask(script.prompter(), have, ARCH_HINT, model="tiny:1b")
        self.assertEqual((answers.ollama_model, answers.pull_model), ("tiny:1b", False))
        self.assertIn("already downloaded", script.text())
        self.assertEqual(q.unattended("local", None, None, have, "tiny:1b").ollama_model, "tiny:1b")
        self.assertEqual(q.unattended(None, None, None, have, "tiny:1b").ai, "local")

    def test_nonsense_is_asked_again_then_the_default_is_taken(self) -> None:
        answers, script = self.ask("9", "cloud", "2", "", "")
        self.assertEqual(answers.ai, "cloud")
        self.assertIn("Type a number from 1 to 3.", script.text())
        answers, _ = self.ask("x", "x", "x")
        self.assertEqual(answers.ai, "none")

    def test_typing_the_default_theme_keeps_it(self) -> None:
        answers, _ = self.ask("", "Mountains", "")
        self.assertEqual(answers.theme, "")

    def test_asked_again_enter_keeps_what_the_person_has(self) -> None:
        script = Scripted("2", "2", "", "", "", "")
        answers = q.ask(script.prompter(), NO_OLLAMA, ARCH_HINT, first_time=False, ai_wallpapers_now=True)
        self.assertTrue(answers.ai_wallpapers)
        self.assertEqual(answers.theme, "")
        self.assertIn("keep current", "\n".join(script.prompts))
        self.assertNotIn("First theme", script.text())
        script = Scripted("", "tokyo at night")
        self.assertEqual(q.ask(script.prompter(), NO_OLLAMA, ARCH_HINT, first_time=False).theme, "tokyo at night")


class Unattended(unittest.TestCase):
    def test_nothing_chosen_never_downloads(self) -> None:
        self.assertEqual(q.unattended(None, None, None, NO_OLLAMA).ai, "none")
        self.assertEqual(q.unattended(None, None, None, EMPTY).ai, "none")
        ready = q.unattended(None, None, None, WITH_DEFAULT)
        self.assertEqual((ready.ai, ready.pull_model), ("local", False))

    def test_explicit_choices(self) -> None:
        cloud = q.unattended("cloud", None, "dunes", NO_OLLAMA)
        self.assertEqual((cloud.ai, cloud.provider, cloud.theme), ("cloud", "gemini", "dunes"))
        self.assertEqual(q.unattended("cloud", "openai", None, NO_OLLAMA).provider, "openai")
        self.assertEqual(q.unattended("local", None, None, NO_OLLAMA).ai, "local")
        self.assertEqual(q.unattended("none", None, None, WITH_DEFAULT).ai, "none")


class Applying(unittest.TestCase):
    def test_settings_for_each_choice(self) -> None:
        none = q.apply_to_config(q.Answers(ai="none"), AuraConfig())
        self.assertEqual((none.llm_provider, none.ollama_enabled, none.ai_wallpapers_enabled), ("auto", False, False))
        cloud = q.apply_to_config(q.Answers(ai="cloud", provider="anthropic", ai_wallpapers=True), AuraConfig())
        self.assertEqual((cloud.llm_provider, cloud.ollama_enabled, cloud.ai_wallpapers_enabled), ("anthropic", False, True))
        local = q.apply_to_config(q.Answers(ai="local", ollama_model="llama4:8b"), AuraConfig())
        self.assertEqual((local.llm_provider, local.ollama_enabled, local.ollama_model), ("ollama", True, "llama4:8b"))

    def test_a_picture_model_already_set_up_is_left_on(self) -> None:
        drawing = lambda: AuraConfig(ai_wallpapers_enabled=True)
        self.assertTrue(q.apply_to_config(q.Answers(ai="local"), drawing()).ai_wallpapers_enabled)
        self.assertTrue(q.apply_to_config(q.Answers(ai="cloud", provider="anthropic"), drawing()).ai_wallpapers_enabled)
        self.assertFalse(
            q.apply_to_config(q.Answers(ai="cloud", provider="gemini", ai_wallpapers=False), drawing()).ai_wallpapers_enabled
        )
        self.assertFalse(q.apply_to_config(q.Answers(ai="none"), drawing()).ai_wallpapers_enabled)

    def extras(self, answers: q.Answers, *, saved: bool = True, pulled: bool = True):
        out: list[str] = []
        keys: list[tuple[str, str]] = []
        pulls: list[str] = []

        def save_key(provider: str, key: str) -> bool:
            keys.append((provider, key))
            return saved

        def pull(model: str) -> bool:
            pulls.append(model)
            return pulled

        q.apply_extras(answers, out.append, save_key=save_key, pull=pull)
        return "\n".join(out), keys, pulls

    def test_key_is_saved_and_never_printed(self) -> None:
        text, keys, pulls = self.extras(q.Answers(ai="cloud", provider="gemini", api_key="secret-1"))
        self.assertEqual(keys, [("gemini", "secret-1")])
        self.assertEqual(pulls, [])
        self.assertIn("key saved", text)
        self.assertNotIn("secret-1", text)

    def test_cancelled_wallet_says_where_to_add_the_key(self) -> None:
        text, _, _ = self.extras(q.Answers(ai="cloud", provider="openai", api_key="k"), saved=False)
        self.assertIn("could not be saved", text)
        self.assertIn("Configure", text)

    def test_no_key_given(self) -> None:
        text, keys, _ = self.extras(q.Answers(ai="cloud", provider="anthropic"))
        self.assertEqual(keys, [])
        self.assertIn("no key yet", text)

    def test_model_download(self) -> None:
        text, _, pulls = self.extras(q.Answers(ai="local", pull_model=True))
        self.assertEqual(pulls, [q.DEFAULT_OLLAMA_MODEL])
        self.assertIn("is ready", text)
        text, _, _ = self.extras(q.Answers(ai="local", pull_model=True), pulled=False)
        self.assertIn("did not finish", text)
        _, _, pulls = self.extras(q.Answers(ai="local", ollama_model="gemma4:26b"))
        self.assertEqual(pulls, [])

    def test_photos_only_downloads_and_saves_nothing(self) -> None:
        text, keys, pulls = self.extras(q.Answers())
        self.assertEqual((keys, pulls), ([], []))
        self.assertIn("photos only", text)


class OllamaDetection(unittest.TestCase):
    def test_running_with_models(self) -> None:
        def fetch(url: str) -> bytes:
            self.assertEqual(url, "http://127.0.0.1:11434/api/tags")
            return json.dumps({"models": [{"name": "qwen3.5:9b"}, {"name": "tiny:latest"}]}).encode()

        state = q.ollama_state("http://127.0.0.1:11434/", lambda name: None, fetch)
        self.assertTrue(state.installed and state.running)
        self.assertTrue(state.has("qwen3.5:9b"))
        self.assertTrue(state.has("tiny"))
        self.assertFalse(state.has("gemma4:26b"))

    def test_installed_but_not_answering(self) -> None:
        def fetch(url: str) -> bytes:
            raise ConnectionRefusedError

        self.assertEqual(q.ollama_state("http://x", lambda name: "/usr/bin/ollama", fetch), STOPPED)
        self.assertEqual(q.ollama_state("http://x", lambda name: None, fetch), NO_OLLAMA)

    def test_install_hint_by_distribution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            release = Path(tmp) / "os-release"
            release.write_text('NAME="CachyOS Linux"\nID=cachyos\nID_LIKE=arch\n')
            self.assertEqual(q.ollama_install_hint(release)[0], "sudo pacman -S ollama")
            release.write_text('ID=fedora\n')
            self.assertIn("ollama.com/download", q.ollama_install_hint(release)[0])
            self.assertIn("ollama.com/download", q.ollama_install_hint(Path(tmp) / "missing")[0])


class GuidedSetup(HomeCase):
    def run_guided(self, *lines: str, ollama: q.OllamaState = NO_OLLAMA, checks=lambda: [], **kwargs):
        script = Scripted(*lines)
        self.events: list[str] = []
        self.setup_calls: list[dict] = []
        self.keys: list[tuple[str, str]] = []

        def setup_fn(**call):
            call.pop("out")
            self.setup_calls.append(call)
            # what the daemon will read when the service starts
            config_file = get_paths().config_file
            self.config_at_start = load_config(config_file) if config_file.exists() else None
            self.events.append("setup")
            return 0

        def save_key(provider: str, key: str) -> bool:
            self.keys.append((provider, key))
            self.events.append("key")
            return True

        def set_theme(theme: str, out) -> bool:
            self.events.append(f"theme:{theme}")
            return True

        defaults = dict(
            out=script.shown.append, interactive=True, prompter=script.prompter(), setup_fn=setup_fn,
            save_key=save_key, pull=lambda model: self.events.append(f"pull:{model}") or True,
            set_theme=set_theme, ollama=ollama, precheck=checks,
        )
        code = install.guided_setup(**{**defaults, **kwargs})
        return code, script

    def test_first_setup_asks_then_installs_with_the_answers(self) -> None:
        code, script = self.run_guided("2", "1", "sk-abc", "misty forests", "n")
        self.assertEqual(code, 0)
        self.assertIn("Three short questions", script.text())
        # the settings and the key are in place before the service starts; the theme comes after
        self.assertEqual(self.events, ["key", "setup", "theme:misty forests"])
        self.assertEqual(self.keys, [("anthropic", "sk-abc")])
        self.assertEqual(self.config_at_start.llm_provider, "anthropic")
        self.assertFalse(self.config_at_start.ollama_enabled)
        self.assertEqual(self.setup_calls, [{"add_to_panel": False, "start": True}])
        self.assertNotIn("sk-abc", script.text())
        self.assertNotIn("sk-abc", get_paths().config_file.read_text())

    def test_enter_through_everything(self) -> None:
        code, _ = self.run_guided()
        self.assertEqual(code, 0)
        self.assertEqual(self.events, ["setup"])
        self.assertEqual((self.config_at_start.llm_provider, self.config_at_start.ollama_enabled), ("auto", False))
        self.assertEqual(self.setup_calls, [{"add_to_panel": True, "start": True}])

    def test_local_model_is_downloaded_before_the_service_starts(self) -> None:
        code, _ = self.run_guided("3", "", ollama=EMPTY)
        self.assertEqual(code, 0)
        self.assertEqual(self.events, [f"pull:{q.DEFAULT_OLLAMA_MODEL}", "setup"])
        self.assertEqual(self.config_at_start.llm_provider, "ollama")
        self.assertTrue(self.config_at_start.ollama_enabled)

    def test_second_run_keeps_every_choice_and_asks_nothing(self) -> None:
        self.run_guided("2", "3", "")
        self.assertEqual(self.config_at_start.llm_provider, "openai")
        code, script = self.run_guided("3", "", ollama=EMPTY)  # typed answers must be ignored
        self.assertEqual(code, 0)
        self.assertEqual(script.prompts, [])
        self.assertEqual(self.events, ["setup"])
        self.assertEqual(self.config_at_start.llm_provider, "openai")

    def test_ask_flag_asks_again(self) -> None:
        self.run_guided()
        code, script = self.run_guided("3", "", ollama=WITH_DEFAULT, ask=True)
        self.assertEqual(code, 0)
        self.assertEqual(len(script.prompts), 4)
        self.assertEqual(self.config_at_start.llm_provider, "ollama")

    def test_no_terminal_takes_safe_defaults(self) -> None:
        code, script = self.run_guided("2", ollama=EMPTY, interactive=False)
        self.assertEqual(code, 0)
        self.assertEqual(script.prompts, [])
        self.assertEqual(self.events, ["setup"])  # nothing downloaded
        self.assertEqual(self.config_at_start.llm_provider, "auto")

    def test_yes_flag_and_command_line_choices_ask_nothing(self) -> None:
        code, script = self.run_guided("3", assume_yes=True, theme="dunes")
        self.assertEqual(script.prompts, [])
        self.assertEqual(self.events, ["setup", "theme:dunes"])

    def test_choices_on_the_command_line_apply_even_later(self) -> None:
        self.run_guided()
        code, script = self.run_guided(ai="cloud", provider="gemini")
        self.assertEqual(script.prompts, [])
        self.assertEqual(self.config_at_start.llm_provider, "gemini")
        self.assertIn("no key yet", script.text())

    def test_model_flag_reaches_the_settings(self) -> None:
        code, script = self.run_guided(ai="local", model="tiny:1b", ollama=EMPTY)
        self.assertEqual(self.events, ["setup"])  # unattended: never downloads
        self.assertEqual(self.config_at_start.ollama_model, "tiny:1b")
        self.assertIn("ollama pull tiny:1b", script.text())

    def test_no_panel_flag_wins_over_the_answer(self) -> None:
        code, _ = self.run_guided("", "", "y", add_to_panel=False)
        self.assertEqual(self.setup_calls, [{"add_to_panel": False, "start": True}])

    def test_no_questions_when_the_computer_cannot_run_aura(self) -> None:
        failing = lambda: [install.Check("fail", "KDE Plasma", "not found")]
        code, script = self.run_guided("2", checks=failing)
        self.assertEqual(script.prompts, [])
        self.assertFalse(get_paths().config_file.exists())
        self.assertEqual(self.events, ["setup"])  # setup itself reports the problem

    def test_theme_is_not_set_when_the_service_is_not_started(self) -> None:
        code, _ = self.run_guided("", "dunes", "", start=False)
        self.assertEqual(self.events, ["setup"])


if __name__ == "__main__":
    unittest.main()
