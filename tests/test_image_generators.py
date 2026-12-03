"""Tests for the Cloudflare and local (Z-Image Turbo) image generators, the provider chain, and
the hidden-wallpapers ("Never show") list."""

from __future__ import annotations

import asyncio
import base64
import io
import os
import stat
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from aiohttp import web
from PIL import Image

from aura.ai_image import (
    AUTO_LOCAL_MODEL,
    LOCAL_MODEL_FILES,
    LOCAL_MODELS,
    generate_ai_wallpaper_detailed,
    generation_size,
    is_on_ac_power,
    local_generation_command,
    local_idle_reason,
    local_model_ram_gb,
    local_model_status,
)
from aura.config import VALID_LOCAL_AI_MODELS, AuraConfig

# The machine running the tests may be busy: make the idle check see a quiet computer.
_QUIET = [
    patch("aura.ai_image._cpu_busy_fraction", new=AsyncMock(return_value=0.02)),
    patch("aura.ai_image._mem_available_gb", new=MagicMock(return_value=64.0)),
    patch("aura.ai_image.os.getloadavg", new=MagicMock(return_value=(0.1, 0.1, 0.1))),
]


def _quiet(cls):  # noqa: ANN001, ANN202
    for p in _QUIET:
        cls = p(cls)
    return cls
from aura.daemon import AuraDaemon
from aura.db import AuraDB
from aura.paths import get_paths


def _jpeg_b64(width: int, height: int) -> str:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (40, 60, 90)).save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode()


def _power_tree(root: Path, mains_online: str | None, battery: bool = True) -> Path:
    if mains_online is not None:
        (root / "ADP0").mkdir(parents=True)
        (root / "ADP0" / "type").write_text("Mains\n")
        (root / "ADP0" / "online").write_text(mains_online + "\n")
    if battery:
        (root / "BAT0").mkdir(parents=True)
        (root / "BAT0" / "type").write_text("Battery\n")
    return root


class _FakeCloudflare:
    """Minimal stand-in for the Workers AI REST endpoint."""

    def __init__(self, mode: str = "ok") -> None:
        self.mode = mode
        self.calls: list[tuple[str, dict[str, str]]] = []

    async def handle(self, request: web.Request) -> web.Response:
        model = request.match_info["model"]
        fields: dict[str, str] = {}
        if request.content_type.startswith("multipart/"):
            async for part in await request.multipart():
                fields[part.name] = (await part.read()).decode()
        else:
            fields = {k: str(v) for k, v in (await request.json()).items()}
        self.calls.append((model, fields))
        if request.headers.get("Authorization") != "Bearer good-token":
            return web.json_response({"success": False, "errors": [{"message": "bad token"}]}, status=401)
        if self.mode == "quota":
            return web.json_response(
                {"success": False, "errors": [{"message": "daily free allocation of 10,000 neurons used"}]},
                status=429,
            )
        if self.mode == "klein-missing" and "klein" in model:
            return web.json_response({"success": False, "errors": [{"message": "no such model"}]}, status=400)
        if model.endswith("flux-1-schnell"):
            return web.json_response({"result": {"image": _jpeg_b64(1024, 1024)}, "success": True})
        width, height = int(fields["width"]), int(fields["height"])
        return web.json_response({"result": {"image": _jpeg_b64(width, height)}, "success": True})

    async def start(self) -> tuple[web.AppRunner, str]:
        app = web.Application()
        app.router.add_post("/accounts/{acct}/ai/run/{model:.*}", self.handle)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        return runner, f"http://127.0.0.1:{port}"


def _fake_sd_cli(path: Path, *, fail: bool = False) -> Path:
    """An executable that behaves like sd-cli: reads -W/-H/-o and writes a PNG."""
    script = textwrap.dedent(
        f"""\
        #!/usr/bin/env python3
        import sys
        from PIL import Image
        args = sys.argv[1:]
        if {fail!r}:
            print("CUDA error: out of memory"); sys.exit(1)
        w = int(args[args.index("-W") + 1]); h = int(args[args.index("-H") + 1])
        Image.new("RGB", (w, h), (10, 20, 30)).save(args[args.index("-o") + 1])
        """
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class TestHelpers(unittest.TestCase):
    def test_ac_power_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(is_on_ac_power(_power_tree(Path(tmp) / "on", "1")))
            self.assertFalse(is_on_ac_power(_power_tree(Path(tmp) / "off", "0")))
            # No mains sensor at all (a desktop) counts as plugged in.
            self.assertTrue(is_on_ac_power(_power_tree(Path(tmp) / "desk", None, battery=False)))

    def test_generation_size_matches_display_aspect(self) -> None:
        self.assertEqual(generation_size(2560, 1600), (1792, 1120))
        w, h = generation_size(3840, 2160)
        self.assertEqual((w % 16, h % 16), (0, 0))
        self.assertAlmostEqual(w / h, 16 / 9, delta=0.02)

    def test_local_model_status_and_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            models = Path(tmp) / "models"
            binary = Path(tmp) / "bin" / "sd-cli"
            status = local_model_status(models, binary)
            self.assertFalse(status["installed"])
            self.assertIn("sd-cli", status["missing"])
            models.mkdir()
            for name in LOCAL_MODEL_FILES.values():
                (models / name).write_bytes(b"x")
            _fake_sd_cli(binary)
            self.assertTrue(local_model_status(models, binary)["installed"])
            cmd = local_generation_command(binary, models, "a lake", Path(tmp) / "o.png", 1792, 1120, 7)
            self.assertIn("--offload-to-cpu", cmd)
            self.assertEqual(cmd[cmd.index("-W") + 1], "1792")
            self.assertEqual(cmd[cmd.index("--llm") + 1], str(models / LOCAL_MODEL_FILES["llm"]))


@_quiet
@patch("aura.ai_image._gpu_busy", new=AsyncMock(return_value=False))
class TestProviderChain(unittest.TestCase):
    def _run(self, coro):  # noqa: ANN001
        return asyncio.run(coro)

    def test_cloudflare_klein_multipart_success(self) -> None:
        async def go() -> None:
            fake = _FakeCloudflare()
            runner, base = await fake.start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    async with aiohttp.ClientSession() as sess:
                        res = await generate_ai_wallpaper_detailed(
                            sess, prompt="misty fjord at dawn", cache_dir=Path(tmp),
                            cloudflare_account_id="abc123", cloudflare_api_token="good-token",
                            cloudflare_api_base=base,
                        )
                    self.assertIsNotNone(res.image)
                    self.assertEqual(res.image.provider, "cloudflare")
                    self.assertEqual(res.image.model, "flux-2-klein-9b")
                    self.assertEqual((res.image.width, res.image.height), (1792, 1120))
                    model, fields = fake.calls[0]
                    self.assertEqual(model, "@cf/black-forest-labs/flux-2-klein-9b")
                    self.assertEqual(fields["width"], "1792")
                    self.assertIn("fjord", fields["prompt"])
            finally:
                await runner.cleanup()

        self._run(go())

    def test_cloudflare_falls_back_to_schnell_json(self) -> None:
        async def go() -> None:
            fake = _FakeCloudflare("klein-missing")
            runner, base = await fake.start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    async with aiohttp.ClientSession() as sess:
                        res = await generate_ai_wallpaper_detailed(
                            sess, prompt="desert dunes", cache_dir=Path(tmp),
                            cloudflare_account_id="abc123", cloudflare_api_token="good-token",
                            cloudflare_api_base=base,
                        )
                    self.assertEqual(res.image.model, "flux-1-schnell")
                    self.assertEqual([m.rsplit("/", 1)[-1] for m, _ in fake.calls],
                                     ["flux-2-klein-9b", "flux-2-klein-4b", "flux-1-schnell"])
                    self.assertEqual(fake.calls[-1][1]["steps"], "8")
            finally:
                await runner.cleanup()

        self._run(go())

    def test_cloudflare_quota_cools_down_then_local_on_ac(self) -> None:
        async def go() -> None:
            fake = _FakeCloudflare("quota")
            runner, base = await fake.start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    models = root / "models"
                    models.mkdir()
                    for name in LOCAL_MODEL_FILES.values():
                        (models / name).write_bytes(b"x")
                    binary = _fake_sd_cli(root / "bin" / "sd-cli")
                    cooldowns: dict[str, float] = {}
                    kwargs = dict(
                        prompt="aurora over mountains", cache_dir=root / "cache",
                        cloudflare_account_id="abc123", cloudflare_api_token="good-token",
                        cloudflare_api_base=base, local_sd_binary=binary, local_model_dir=models,
                        power_dir=_power_tree(root / "ps", "1"), cooldowns=cooldowns,
                    )
                    async with aiohttp.ClientSession() as sess:
                        res = await generate_ai_wallpaper_detailed(sess, **kwargs)
                        self.assertEqual(res.image.provider, "local")
                        self.assertEqual(res.image.model, "z-image-turbo")
                        self.assertIn("cloudflare", cooldowns)  # until Cloudflare's daily reset
                        calls_after_first = len(fake.calls)
                        await generate_ai_wallpaper_detailed(sess, **kwargs)
                        self.assertEqual(len(fake.calls), calls_after_first)  # skipped while cooling down
            finally:
                await runner.cleanup()

        self._run(go())

    def test_local_skipped_on_battery_and_reports_each_provider(self) -> None:
        async def go() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                models = root / "models"
                models.mkdir()
                for name in LOCAL_MODEL_FILES.values():
                    (models / name).write_bytes(b"x")
                binary = _fake_sd_cli(root / "bin" / "sd-cli")
                async with aiohttp.ClientSession() as sess:
                    res = await generate_ai_wallpaper_detailed(
                        sess, prompt="x", cache_dir=root / "cache", local_sd_binary=binary,
                        local_model_dir=models, power_dir=_power_tree(root / "ps", "0"),
                    )
                self.assertIsNone(res.image)
                self.assertIn("Local model: skipped on battery power", res.error)

                failing = _fake_sd_cli(root / "bin2" / "sd-cli", fail=True)
                async with aiohttp.ClientSession() as sess:
                    res = await generate_ai_wallpaper_detailed(
                        sess, prompt="x", cache_dir=root / "cache", local_sd_binary=failing,
                        local_model_dir=models, power_dir=_power_tree(root / "ps2", "1"),
                    )
                self.assertIsNone(res.image)
                self.assertIn("out of memory", res.error)

        self._run(go())


@_quiet
class TestGpuBusy(unittest.TestCase):
    def test_local_waits_while_gpu_is_busy(self) -> None:
        async def go() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                models = root / "models"
                models.mkdir()
                for name in LOCAL_MODEL_FILES.values():
                    (models / name).write_bytes(b"x")
                binary = _fake_sd_cli(root / "bin" / "sd-cli")
                with patch("aura.ai_image._gpu_busy", new=AsyncMock(return_value=True)):
                    async with aiohttp.ClientSession() as sess:
                        res = await generate_ai_wallpaper_detailed(
                            sess, prompt="x", cache_dir=root / "cache", local_sd_binary=binary,
                            local_model_dir=models, power_dir=_power_tree(root / "ps", "1"),
                        )
                self.assertIsNone(res.image)
                self.assertIn("GPU is busy", res.error)

        asyncio.run(go())


def _install(models: Path, key: str) -> None:
    models.mkdir(parents=True, exist_ok=True)
    for name in LOCAL_MODELS[key].files.values():
        (models / name).write_bytes(b"x" * 1000)


class TestLocalModelChoice(unittest.TestCase):
    def test_registry_matches_config_choices(self) -> None:
        self.assertEqual(set(LOCAL_MODELS) | {AUTO_LOCAL_MODEL}, set(VALID_LOCAL_AI_MODELS))
        self.assertEqual(AuraConfig(local_ai_model="Auto").normalize().local_ai_model, "auto")
        self.assertEqual(AuraConfig(local_ai_model="KREA2-turbo").normalize().local_ai_model, "krea2-turbo")
        self.assertEqual(AuraConfig(local_ai_model="flux9000").normalize().local_ai_model, "z-image-turbo")
        self.assertEqual(AuraConfig(ai_imagination="Often").normalize().ai_imagination, "often")
        self.assertEqual(AuraConfig(ai_imagination="wild").normalize().ai_imagination, "sometimes")

    def test_heavy_model_command_and_ram_need(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            models = Path(tmp) / "models"
            _install(models, "ernie-image-turbo")
            binary = _fake_sd_cli(Path(tmp) / "bin" / "sd-cli")
            self.assertTrue(local_model_status(models, binary, "ernie-image-turbo")["installed"])
            self.assertFalse(local_model_status(models, binary, "krea2-turbo")["installed"])
            cmd = local_generation_command(
                binary, models, "a lake", Path(tmp) / "o.png", 1792, 1120, 7, "ernie-image-turbo"
            )
            files = LOCAL_MODELS["ernie-image-turbo"].files
            self.assertEqual(cmd[cmd.index("--diffusion-model") + 1], str(models / files["diffusion"]))
            self.assertEqual(cmd[cmd.index("--vae") + 1], str(models / files["vae"]))
            # the measured use plus 2 GB headroom; the heavier the model, the more it needs
            self.assertEqual(local_model_ram_gb("ernie-image-turbo"), 12.5)
            needs = [local_model_ram_gb(key) for key in ("z-image-turbo", "ernie-image-turbo", "krea2-turbo")]
            self.assertEqual(needs, sorted(needs))

    def test_idle_reasons(self) -> None:
        async def go() -> None:
            with patch("aura.ai_image.os.getloadavg", return_value=(0.1, 0.1, 0.1)), patch(
                "aura.ai_image._gpu_busy", new=AsyncMock(return_value=False)
            ):
                with patch("aura.ai_image._cpu_busy_fraction", new=AsyncMock(return_value=0.6)):
                    self.assertIn("CPU is busy", await local_idle_reason(4.0) or "")
                with patch("aura.ai_image._cpu_busy_fraction", new=AsyncMock(return_value=0.05)):
                    with patch("aura.ai_image._mem_available_gb", return_value=9.0):
                        self.assertIn("RAM", await local_idle_reason(18.0) or "")
                        self.assertIsNone(await local_idle_reason(8.0))
            with patch("aura.ai_image.os.getloadavg", return_value=(64.0, 64.0, 64.0)):
                self.assertIn("busy", await local_idle_reason(1.0) or "")

        asyncio.run(go())


@_quiet
@patch("aura.ai_image._gpu_busy", new=AsyncMock(return_value=False))
class TestLocalModelFallback(unittest.TestCase):
    def test_missing_heavy_model_uses_light_and_busy_computer_waits(self) -> None:
        async def go() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                models = root / "models"
                _install(models, "z-image-turbo")
                binary = _fake_sd_cli(root / "bin" / "sd-cli")
                async with aiohttp.ClientSession() as sess:
                    res = await generate_ai_wallpaper_detailed(
                        sess, prompt="x", cache_dir=root / "cache", local_sd_binary=binary,
                        local_model_dir=models, power_dir=_power_tree(root / "ps", "1"),
                        local_model_key="krea2-turbo",
                    )
                    self.assertIsNotNone(res.image, res.error)
                    self.assertEqual(res.image.model, "z-image-turbo")
                    with patch("aura.ai_image._cpu_busy_fraction", new=AsyncMock(return_value=0.9)):
                        busy = await generate_ai_wallpaper_detailed(
                            sess, prompt="x", cache_dir=root / "cache", local_sd_binary=binary,
                            local_model_dir=models, power_dir=_power_tree(root / "ps2", "1"),
                        )
                    self.assertIsNone(busy.image)
                    self.assertIn("CPU is busy", busy.error)

        asyncio.run(go())


class TestHiddenWallpapers(unittest.TestCase):
    def test_hidden_list_and_unhide_over_http(self) -> None:
        async def go() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                env_patch = {
                    "AURA_CONFIG_DIR": str(Path(tmp) / "cfg"),
                    "AURA_DATA_DIR": str(Path(tmp) / "data"),
                    "AURA_CACHE_DIR": str(Path(tmp) / "cache"),
                    "AURA_COLOR_SCHEMES_DIR": str(Path(tmp) / "schemes"),
                }
                with patch.dict(os.environ, env_patch):
                    daemon = AuraDaemon(get_paths())
                    theme = daemon.db.get_active_theme()
                    wp = daemon.db.upsert_wallpaper(
                        source="wallhaven", external_id="h1", url_full="https://w/h1.jpg",
                        url_thumb="https://w/h1-thumb.jpg", title="foggy pier", phash=0x55AA55AA55AA55AA,
                    )
                    daemon.db.record_show(wp["id"], theme["id"], "day")
                    daemon.db.record_downvote(wp["id"], theme["id"], "day", reason="too grey")
                    port = await daemon.start_http_api("127.0.0.1", 0)
                    try:
                        async with aiohttp.ClientSession() as sess:
                            async with sess.get(f"http://127.0.0.1:{port}/api/hidden") as r:
                                body = await r.json()
                            self.assertEqual(body["count"], 1)
                            item = body["hidden"][0]
                            self.assertEqual(item["thumb_url"], "https://w/h1-thumb.jpg")
                            self.assertEqual(item["reason"], "too grey")
                            async with sess.post(
                                f"http://127.0.0.1:{port}/api/unhide", json={"id": wp["id"]}
                            ) as r:
                                body = await r.json()
                            self.assertTrue(body["ok"])
                            self.assertEqual(body["count"], 0)
                            self.assertFalse(daemon.db.is_phash_banned(0x55AA55AA55AA55AA))
                            self.assertEqual(daemon.db.get_wallpaper(wp["id"])["status"], "shown")
                    finally:
                        if daemon._http_runner is not None:
                            await daemon._http_runner.cleanup()
                        daemon.db.close()

        asyncio.run(go())

    def test_db_hidden_ordering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AuraDB(Path(tmp) / "state.db")
            theme = db.get_active_theme()
            ids = []
            for i in range(3):
                wp = db.upsert_wallpaper(source="openverse", external_id=f"o{i}", url_full=f"https://o/{i}.jpg")
                db.record_downvote(wp["id"], theme["id"], "night", now=100.0 + i)
                ids.append(wp["id"])
            self.assertEqual([row["id"] for row in db.get_hidden_wallpapers()], list(reversed(ids)))
            self.assertTrue(db.unhide_wallpaper(ids[0]))
            self.assertFalse(db.unhide_wallpaper(ids[0]))
            db.close()


if __name__ == "__main__":
    unittest.main()
