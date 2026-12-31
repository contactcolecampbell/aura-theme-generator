"""`aura-theme-generator setup | uninstall | doctor`, folder naming and restore on a fresh desktop."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aura import install, plasma
from aura.config import AuraConfig
from aura.paths import APP_DIR_NAME, LEGACY_DIR_NAME, app_dir_name, get_paths, share_dir

PLASMA_6 = (0, "plasmashell 6.8.4", "")
ALL_TOOLS = {
    "plasmashell", "kpackagetool6", "plasma-apply-colorscheme", "kreadconfig6", "systemctl",
    "qdbus6", "kscreen-doctor", "pw-record",
}


class FakeRunner:
    """Records every command; answers from `replies` (matched on the first words)."""

    def __init__(self, replies: dict[tuple[str, ...], tuple[int, str, str]] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.replies = {("plasmashell", "--version"): PLASMA_6, **(replies or {})}

    def __call__(self, argv, timeout: float = 60.0):
        argv = list(argv)
        self.calls.append(argv)
        for prefix, reply in self.replies.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return reply
        return 0, "", ""

    def ran(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.calls if tuple(c[: len(prefix)]) == prefix]


def which_from(tools: set[str]):
    return lambda name: f"/usr/bin/{name}" if name in tools else None


class HomeCase(unittest.TestCase):
    """A made-up home with its own XDG folders, so nothing touches the real desktop."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.env = {
            "HOME": str(self.home),
            "XDG_DATA_HOME": str(self.home / "data"),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "XDG_CACHE_HOME": str(self.home / "cache"),
            "XDG_RUNTIME_DIR": str(self.home / "run"),
            "XDG_DATA_DIRS": str(self.home / "system-share"),
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nowhere",
            "XDG_SESSION_TYPE": "wayland",
        }
        patcher = mock.patch.dict(os.environ, self.env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in list(os.environ):
            if name.startswith("AURA_"):
                self.addCleanup(os.environ.__setitem__, name, os.environ.pop(name))
        home_patch = mock.patch.object(Path, "home", return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        self.out: list[str] = []
        self.loc = install.locations(self.env)

    def text(self) -> str:
        return "\n".join(self.out)


class FolderNames(HomeCase):
    def test_new_install_uses_the_full_name(self) -> None:
        # ~/.config/aura and ~/.cache/aura belong to the Arch `aura` package manager.
        (self.home / "config" / "aura").mkdir(parents=True)
        paths = get_paths()
        self.assertEqual(paths.config_dir, self.home / "config" / APP_DIR_NAME)
        self.assertEqual(paths.data_dir, self.home / "data" / APP_DIR_NAME)
        self.assertEqual(paths.cache_dir, self.home / "cache" / APP_DIR_NAME)

    def test_install_from_before_the_rename_keeps_its_folders(self) -> None:
        legacy = self.home / "data" / LEGACY_DIR_NAME
        legacy.mkdir(parents=True)
        (legacy / "state.db").write_bytes(b"")
        self.assertEqual(app_dir_name(self.home / "data"), LEGACY_DIR_NAME)
        self.assertEqual(get_paths().config_file, self.home / "config" / "aura" / "config.toml")
        self.assertEqual(AuraConfig().local_ai_dir, "~/data/aura/local-model")

    def test_local_model_folder_follows_the_data_folder(self) -> None:
        self.assertEqual(AuraConfig().local_ai_dir, f"~/data/{APP_DIR_NAME}/local-model")

    def test_no_personal_obsidian_default(self) -> None:
        self.assertEqual(AuraConfig().obsidian_vault_path, "")
        self.assertNotIn("Cole", str(get_paths().obsidian_vault_dir))

    def test_share_dir_holds_the_addons(self) -> None:
        share = share_dir()
        self.assertTrue((share / "plasma-applet" / install.APPLET_ID / "metadata.json").exists())
        self.assertTrue((share / "plasma-plugin" / install.WALLPAPER_ID / "metadata.json").exists())
        self.assertTrue((share / "assets" / install.ICON_FILE).exists())
        self.assertEqual(get_paths().assets_dir, share / "assets")


class Doctor(HomeCase):
    def checks(self, **kwargs):
        defaults = dict(
            run=FakeRunner(), env=self.env, which=which_from(ALL_TOOLS), is_root=False,
            root=self.home / "root",
        )
        return install.doctor_checks(**{**defaults, **kwargs})

    def failures(self, **kwargs) -> list[str]:
        return [c.name for c in self.checks(**kwargs) if c.level == "fail"]

    def test_a_plasma_6_wayland_desktop_passes(self) -> None:
        checks = self.checks()
        self.assertEqual([c for c in checks if c.level != "ok"], [])

    def test_plasma_5_or_missing_fails(self) -> None:
        old = FakeRunner({("plasmashell", "--version"): (0, "plasmashell 5.27.11", "")})
        self.assertEqual(self.failures(run=old), ["KDE Plasma"])
        self.assertEqual(self.failures(which=which_from(ALL_TOOLS - {"plasmashell"})), ["KDE Plasma"])

    def test_plasma_version_is_read_offscreen_when_there_is_no_display(self) -> None:
        # over SSH `plasmashell --version` fails for want of a display
        ssh = FakeRunner({
            ("plasmashell", "--version"): (1, "", "could not connect to display"),
            ("env", "QT_QPA_PLATFORM=offscreen", "plasmashell"): (0, "plasmashell 6.8.4", ""),
        })
        self.assertEqual([c for c in self.checks(run=ssh) if c.level != "ok"], [])
        self.assertEqual(install.plasma_version(ssh), (6, 8, 4))

    def test_unreadable_plasma_version_only_warns(self) -> None:
        broken = FakeRunner({
            ("plasmashell", "--version"): (1, "", ""),
            ("env", "QT_QPA_PLATFORM=offscreen", "plasmashell"): (1, "", ""),
        })
        checks = self.checks(run=broken)
        self.assertEqual([c.name for c in checks if c.level == "fail"], [])
        self.assertEqual([c.name for c in checks if c.level == "warn"], ["KDE Plasma"])

    def test_no_desktop_session_fails(self) -> None:
        env = {k: v for k, v in self.env.items() if k != "DBUS_SESSION_BUS_ADDRESS"}
        self.assertEqual(self.failures(env=env), ["Desktop session"])

    def test_root_fails(self) -> None:
        self.assertEqual(self.failures(is_root=True), ["User"])

    def test_x11_and_missing_extras_only_warn(self) -> None:
        env = {**self.env, "XDG_SESSION_TYPE": "x11"}
        tools = ALL_TOOLS - {"qdbus6", "kscreen-doctor", "pw-record"}
        checks = self.checks(env=env, which=which_from(tools))
        self.assertEqual([c.name for c in checks if c.level == "fail"], [])
        self.assertEqual(
            [c.name for c in checks if c.level == "warn"],
            ["Desktop session", "qdbus", "kscreen-doctor", "pw-record"],
        )

    def test_fedora_qdbus_name_counts(self) -> None:
        tools = (ALL_TOOLS - {"qdbus6"}) | {"qdbus-qt6"}
        self.assertEqual(install.qdbus_name(which_from(tools)), "qdbus-qt6")

    def test_missing_websockets_module_fails_only_when_qt_was_found(self) -> None:
        root = self.home / "root"
        self.assertEqual(self.failures(root=root), [])  # no Qt folder found: nothing to say
        (root / "usr/lib/x86_64-linux-gnu/qt6/qml/QtQuick").mkdir(parents=True)
        self.assertEqual(self.failures(root=root), ["Qt WebSockets"])
        module = root / "usr/lib/x86_64-linux-gnu/qt6/qml/QtWebSockets"
        module.mkdir()
        (module / "qmldir").write_text("module QtWebSockets\n")
        self.assertEqual(self.failures(root=root), [])

    def test_missing_required_tool_fails(self) -> None:
        self.assertEqual(
            self.failures(which=which_from(ALL_TOOLS - {"kpackagetool6"})), ["kpackagetool6"]
        )


class Setup(HomeCase):
    def run_setup(self, runner: FakeRunner | None = None, script=lambda s: "added", **kwargs):
        runner = runner or FakeRunner()
        code = install.setup(
            run=runner, out=self.out.append, env=self.env, script=script,
            which=which_from(ALL_TOOLS | {install.APP_COMMAND}), **kwargs,
        )
        return code, runner

    def test_first_setup_installs_everything_and_starts_the_service(self) -> None:
        code, runner = self.run_setup()
        self.assertEqual(code, 0, self.text())
        installs = runner.ran("kpackagetool6")
        self.assertEqual([c[1:4] for c in installs], [["-t", "Plasma/Applet", "-i"], ["-t", "Plasma/Wallpaper", "-i"]])
        self.assertTrue(self.loc.icon_dest.exists())
        unit = self.loc.unit_file.read_text()
        self.assertIn(f"ExecStart=/usr/bin/{install.APP_COMMAND} daemon", unit)
        self.assertIn("WantedBy=graphical-session.target", unit)
        self.assertEqual(
            [c[2:] for c in runner.ran("systemctl", "--user")],
            [["daemon-reload"], ["enable", install.SERVICE_NAME], ["restart", install.SERVICE_NAME]],
        )
        self.assertIn("added to your panel", self.text())

    def test_closing_lines_say_where_to_look_next(self) -> None:
        self.run_setup()
        self.assertIn("click the Aura icon on your panel", self.text())
        self.assertIn(install.GUIDE_URL, self.text())

    def test_closing_lines_do_not_name_a_panel_icon_that_is_not_there(self) -> None:
        self.run_setup(script=lambda s: "error: no panel", add_to_panel=True)
        self.assertNotIn("click the Aura icon", self.text())
        self.out.clear()
        self.run_setup(add_to_panel=False)
        self.assertNotIn("click the Aura icon", self.text())
        self.assertIn(install.GUIDE_URL, self.text())

    def test_second_setup_updates_instead_of_failing(self) -> None:
        for d in (self.loc.applet_dir, self.loc.wallpaper_dir):
            d.mkdir(parents=True)
            (d / "metadata.json").write_text("{}")
        code, runner = self.run_setup(script=lambda s: "present")
        self.assertEqual(code, 0, self.text())
        self.assertEqual([c[3] for c in runner.ran("kpackagetool6")], ["-u", "-u"])
        self.assertIn("log out and back in", self.text())
        self.assertIn("already on your panel", self.text())

    def test_system_package_copies_are_not_installed_twice(self) -> None:
        for kind, pid in (("plasmoids", install.APPLET_ID), ("wallpapers", install.WALLPAPER_ID)):
            d = self.home / "system-share" / "plasma" / kind / pid
            d.mkdir(parents=True)
            (d / "metadata.json").write_text("{}")
        code, runner = self.run_setup()
        self.assertEqual(code, 0, self.text())
        self.assertEqual(runner.ran("kpackagetool6"), [])

    def test_failed_check_changes_nothing(self) -> None:
        runner = FakeRunner({("plasmashell", "--version"): (0, "plasmashell 5.27.11", "")})
        code, runner = self.run_setup(runner)
        self.assertEqual(code, 1)
        self.assertEqual(runner.ran("kpackagetool6"), [])
        self.assertFalse(self.loc.unit_file.exists())
        self.assertIn("Nothing was changed", self.text())

    def test_earlier_hand_installed_service_is_left_alone(self) -> None:
        self.loc.unit_dir.mkdir(parents=True)
        self.loc.legacy_unit_file.write_text("[Service]\nExecStart=/home/x/.local/bin/aurad\n")
        code, runner = self.run_setup()
        self.assertEqual(code, 0, self.text())
        self.assertFalse(self.loc.unit_file.exists())
        self.assertEqual(runner.ran("systemctl"), [])
        self.assertIn("left as it is", self.text())

    def test_no_panel_and_no_start(self) -> None:
        scripts: list[str] = []
        code, runner = self.run_setup(script=scripts.append, add_to_panel=False, start=False)
        self.assertEqual(code, 0, self.text())
        self.assertEqual(scripts, [])
        self.assertTrue(self.loc.unit_file.exists())
        self.assertEqual([c[2:] for c in runner.ran("systemctl", "--user")], [["daemon-reload"]])

    def test_plasma_unreachable_explains_how_to_add_the_widget(self) -> None:
        def broken(_script: str) -> str:
            raise RuntimeError("no plasmashell")

        code, _ = self.run_setup(script=broken)
        self.assertEqual(code, 0, self.text())
        self.assertIn("Add Widgets", self.text())

    def test_kpackagetool_failure_stops_setup(self) -> None:
        runner = FakeRunner({("kpackagetool6",): (1, "", "broken package")})
        code, _ = self.run_setup(runner)
        self.assertEqual(code, 1)
        self.assertIn("broken package", self.text())
        self.assertFalse(self.loc.unit_file.exists())

    def test_service_path_with_a_space_is_quoted(self) -> None:
        line, env = install.service_command(lambda name: "/home/a b/.local/bin/" + name)
        self.assertEqual(line, f'"/home/a b/.local/bin/{install.APP_COMMAND}" daemon')
        self.assertEqual(env, [])

    def test_source_checkout_runs_through_python(self) -> None:
        with mock.patch.object(install.sys, "argv", ["/somewhere/aura/cli.py"]):
            line, env = install.service_command(lambda name: None)
        self.assertTrue(line.endswith("-m aura.cli daemon"), line)
        self.assertEqual(len(env), 1)
        self.assertIn("PYTHONPATH=", env[0])


class Uninstall(HomeCase):
    def prepare_installed(self) -> None:
        for d in (self.loc.applet_dir, self.loc.wallpaper_dir):
            d.mkdir(parents=True)
            (d / "metadata.json").write_text("{}")
        self.loc.icon_dest.parent.mkdir(parents=True)
        self.loc.icon_dest.write_text("<svg/>")
        self.loc.unit_dir.mkdir(parents=True)
        self.loc.unit_file.write_text("[Service]\n")
        self.paths = get_paths()
        for d in (self.paths.config_dir, self.paths.data_dir, self.paths.cache_dir, self.paths.color_schemes_dir):
            d.mkdir(parents=True, exist_ok=True)
        (self.paths.config_dir / "config.toml").write_text("")
        (self.paths.color_schemes_dir / "AuraDynamicA.colors").write_text("")
        (self.paths.color_schemes_dir / "Other.colors").write_text("")

    def run_uninstall(self, restore=None, script=lambda s: "1", **kwargs):
        runner = FakeRunner()
        self.restored: list[Path] = []

        def fake_restore(paths):
            self.restored.append(paths.original_snapshot_path)
            return {"restored": True, "color_scheme": "BreezeLight"}

        code = install.uninstall(
            run=runner, out=self.out.append, env=self.env, script=script,
            restore=restore or fake_restore, **kwargs,
        )
        return code, runner

    def test_uninstall_undoes_setup_and_keeps_data(self) -> None:
        self.prepare_installed()
        self.paths.original_snapshot_path.write_text("{}")
        code, runner = self.run_uninstall()
        self.assertEqual(code, 0, self.text())
        # the service stops before the desktop is restored, so it cannot undo the restore
        self.assertEqual(runner.calls[0], ["systemctl", "--user", "disable", "--now", install.SERVICE_NAME])
        self.assertEqual(len(self.restored), 1)
        self.assertEqual([c[3:] for c in runner.ran("kpackagetool6")], [["-r", install.APPLET_ID], ["-r", install.WALLPAPER_ID]])
        self.assertFalse(self.loc.icon_dest.exists())
        self.assertFalse(self.loc.unit_file.exists())
        self.assertFalse((self.paths.color_schemes_dir / "AuraDynamicA.colors").exists())
        self.assertTrue((self.paths.color_schemes_dir / "Other.colors").exists())
        self.assertTrue((self.paths.config_dir / "config.toml").exists())
        self.assertIn("BreezeLight", self.text())
        self.assertIn("--purge", self.text())
        # the record of the old desktop is used up: a later install takes a new one
        self.assertFalse(self.paths.original_snapshot_path.exists())

    def test_desktop_is_not_touched_when_aura_never_changed_it(self) -> None:
        self.prepare_installed()
        code, _ = self.run_uninstall()
        self.assertEqual(code, 0, self.text())
        self.assertEqual(self.restored, [])
        self.assertIn("had not changed", self.text())

    def test_purge_deletes_settings_data_and_cache(self) -> None:
        self.prepare_installed()
        with mock.patch.object(install, "_delete_saved_keys") as keys:
            code, _ = self.run_uninstall(purge=True)
        self.assertEqual(code, 0, self.text())
        keys.assert_called_once()
        for d in (self.paths.config_dir, self.paths.data_dir, self.paths.cache_dir):
            self.assertFalse(d.exists(), d)

    def test_purge_never_deletes_the_old_aura_folders(self) -> None:
        legacy = self.home / "data" / LEGACY_DIR_NAME
        legacy.mkdir(parents=True)
        (legacy / "state.db").write_bytes(b"")
        self.prepare_installed()
        self.assertEqual(self.paths.config_dir.name, LEGACY_DIR_NAME)
        with mock.patch.object(install, "_delete_saved_keys") as keys:
            code, _ = self.run_uninstall(purge=True)
        self.assertEqual(code, 0, self.text())
        keys.assert_not_called()
        self.assertTrue((legacy / "state.db").exists())
        self.assertTrue((self.paths.config_dir / "config.toml").exists())
        self.assertIn("delete them yourself", self.text())

    def test_refuses_on_an_earlier_hand_installed_aura(self) -> None:
        self.prepare_installed()
        self.loc.legacy_unit_file.write_text("[Service]\n")
        self.paths.original_snapshot_path.write_text("{}")
        code, runner = self.run_uninstall()
        self.assertEqual(code, 1)
        self.assertEqual(runner.calls, [])
        self.assertEqual(self.restored, [])
        self.assertTrue(self.loc.applet_dir.exists())
        self.assertIn("nothing was changed", self.text())

    def test_failed_restore_is_reported_and_the_rest_still_runs(self) -> None:
        self.prepare_installed()
        self.paths.original_snapshot_path.write_text("{}")

        def broken(_paths):
            raise RuntimeError("plasmashell is not running")

        code, runner = self.run_uninstall(restore=broken)
        self.assertEqual(code, 0, self.text())
        self.assertIn("could not restore", self.text())
        self.assertEqual(len(runner.ran("kpackagetool6")), 2)
        self.assertTrue(self.paths.original_snapshot_path.exists())


class FreshDesktopRestore(HomeCase):
    """A desktop that never changed its look has no ColorScheme key and no wallpaper path."""

    def test_current_scheme_comes_from_the_list_when_the_key_is_empty(self) -> None:
        async def fake_run(args, timeout_s: float = 10.0):
            if args[0] == "kreadconfig6":
                return 0, "", ""
            return 0, "You have the following colour schemes:\n * BreezeDark\n * BreezeLight (current color scheme)", ""

        with mock.patch.object(plasma, "_run_cmd", fake_run):
            self.assertEqual(asyncio.run(plasma.current_color_scheme()), "BreezeLight")

    def test_set_key_wins(self) -> None:
        async def fake_run(args, timeout_s: float = 10.0):
            return (0, "Nordic", "") if args[0] == "kreadconfig6" else (0, " * BreezeLight (current color scheme)", "")

        with mock.patch.object(plasma, "_run_cmd", fake_run):
            self.assertEqual(asyncio.run(plasma.current_color_scheme()), "Nordic")

    def test_restore_clears_the_picture_instead_of_naming_a_cachyos_file(self) -> None:
        paths = get_paths()
        paths.original_snapshot_path.parent.mkdir(parents=True)
        paths.original_snapshot_path.write_text(json.dumps({
            "color_scheme": "BreezeLight",
            "desktops": [
                {"screen": 0, "plugin": "org.kde.image", "image": ""},
                {"screen": 1, "plugin": "org.kde.image", "image": "file:///pics/second.jpg"},
            ],
        }))
        commands: list[list[str]] = []
        scripts: list[str] = []

        async def fake_run(args, timeout_s: float = 10.0):
            commands.append(list(args))
            return 0, "", ""

        async def fake_eval(script: str) -> str:
            scripts.append(script)
            return ""

        with mock.patch.object(plasma, "_run_cmd", fake_run), \
                mock.patch.object(plasma, "_plasmashell_eval", fake_eval), \
                mock.patch.object(plasma, "_remove_external_themes", mock.AsyncMock()):
            result = asyncio.run(plasma.restore_original_desktop(paths))

        self.assertEqual(result["color_scheme"], "BreezeLight")
        self.assertIn(["plasma-apply-colorscheme", "BreezeLight"], commands)
        self.assertEqual(len(scripts), 1)
        self.assertNotIn("cachyos", scripts[0])
        self.assertIn('"image": ""', scripts[0])
        self.assertIn("file:///pics/second.jpg", scripts[0])

    def test_system_wide_fade_plugin_is_found(self) -> None:
        paths = get_paths()
        self.assertFalse(plasma.is_custom_fade_plugin_installed(paths))
        d = self.home / "system-share" / "plasma" / "wallpapers" / "io.aura.fade"
        d.mkdir(parents=True)
        (d / "metadata.json").write_text("{}")
        self.assertTrue(plasma.is_custom_fade_plugin_installed(paths))


class CommandLine(unittest.TestCase):
    def test_local_commands_do_not_need_the_daemon(self) -> None:
        from aura import cli

        with mock.patch.object(install, "doctor", return_value=0) as doctor:
            self.assertEqual(cli.main(["doctor"]), 0)
        doctor.assert_called_once()
        with mock.patch.object(install, "guided_setup", return_value=0) as setup:
            self.assertEqual(cli.main(["setup", "--no-panel", "--provider", "openai", "--theme", "misty forests"]), 0)
        setup.assert_called_once_with(
            ask=False, assume_yes=False, ai="cloud", provider="openai", theme="misty forests",
            model=None, add_to_panel=False, start=True,
        )
        with mock.patch.object(install, "uninstall", return_value=0) as uninstall:
            self.assertEqual(cli.main(["uninstall", "--purge"]), 0)
        uninstall.assert_called_once_with(purge=True)

    def test_program_name(self) -> None:
        from aura import cli

        with mock.patch.object(cli.sys, "argv", ["/home/x/.local/bin/aura-theme-generator"]):
            self.assertEqual(cli.build_parser().prog, "aura-theme-generator")
        with mock.patch.object(cli.sys, "argv", ["/home/x/Projects/aura/aura/cli.py"]):
            self.assertEqual(cli.build_parser().prog, "aura-theme-generator")
        with mock.patch.object(cli.sys, "argv", ["/home/x/.local/bin/aura"]):
            self.assertEqual(cli.build_parser().prog, "aura")


if __name__ == "__main__":
    unittest.main()
