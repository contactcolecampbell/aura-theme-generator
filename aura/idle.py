"""Is this a good moment for a visible change? Keyboard/mouse idle, fullscreen and video checks.

The idle client speaks `ext_idle_notifier_v1` directly (adapted from nightshift's), so it needs no
extra package.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import socket
import struct
from pathlib import Path

LOG = logging.getLogger(__name__)

_DISPLAY, _REGISTRY, _SYNC, _SEAT, _NOTIFIER, _NOTIFICATION = 1, 2, 3, 4, 5, 6

# MPRIS players that can be showing video. Music apps are left out on purpose, so a game with music
# in the background is not mistaken for a film.
VIDEO_PLAYERS = ("brave", "chrom", "firefox", "plasma-browser-integration", "vlc", "mpv", "haruna")

KWIN_SCRIPT_NAME = "aura-fullscreen-probe"
KWIN_SCRIPT = (
    'callDBus("io.aura.Daemon", "/io/aura/Daemon", "io.aura.Daemon", "ReportFullscreen", '
    "!!(workspace.activeWindow && workspace.activeWindow.fullScreen));\n"
)


def _message(obj: int, opcode: int, payload: bytes = b"") -> bytes:
    return struct.pack("=II", obj, ((8 + len(payload)) << 16) | opcode) + payload


def _string(text: str) -> bytes:
    data = text.encode() + b"\0"
    return struct.pack("=I", len(data)) + data + b"\0" * (-len(data) % 4)


class IdleWatcher:
    """`idle` is True once there has been no input for `timeout_s` (video inhibitors ignored)."""

    def __init__(self, timeout_s: float) -> None:
        self.timeout_s = timeout_s
        self.idle = False
        self._sock: socket.socket | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._buf = b""
        self._globals: dict[str, tuple[int, int]] = {}

    @property
    def connected(self) -> bool:
        return self._sock is not None

    def start(self) -> None:
        """Connect to the compositor; safe to call again after a disconnect."""
        if self._sock is not None:
            return
        name = os.environ.get("WAYLAND_DISPLAY")
        if not name:
            return
        path = Path(name)
        if not path.is_absolute():
            path = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / name
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(5.0)
            sock.connect(str(path))
            sock.sendall(
                _message(_DISPLAY, 1, struct.pack("=I", _REGISTRY))
                + _message(_DISPLAY, 0, struct.pack("=I", _SYNC))
            )
            sock.setblocking(False)
        except OSError as exc:
            LOG.debug("Wayland idle watch unavailable: %s", exc)
            return
        self._sock, self._buf, self._globals = sock, b"", {}
        self._loop = asyncio.get_running_loop()
        self._loop.add_reader(sock.fileno(), self._read)

    def stop(self) -> None:
        sock, self._sock = self._sock, None
        self.idle = False
        if sock is None:
            return
        if self._loop is not None:
            self._loop.remove_reader(sock.fileno())
        sock.close()

    def _read(self) -> None:
        if self._sock is None:
            return
        try:
            data = self._sock.recv(65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self.stop()
            return
        self._buf += data
        while self._sock is not None and len(self._buf) >= 8:
            obj, word = struct.unpack_from("=II", self._buf)
            size = word >> 16
            if size < 8 or len(self._buf) < size:
                break
            payload, self._buf = self._buf[8:size], self._buf[size:]
            self._handle(obj, word & 0xFFFF, payload)

    def _handle(self, obj: int, opcode: int, payload: bytes) -> None:
        if obj == _DISPLAY and opcode == 0:
            self.stop()
        elif obj == _REGISTRY and opcode == 0:
            name, length = struct.unpack_from("=II", payload)
            interface = payload[8 : 8 + length - 1].decode(errors="ignore")
            version = struct.unpack_from("=I", payload, 8 + (length + 3) // 4 * 4)[0]
            self._globals.setdefault(interface, (name, version))
        elif obj == _SYNC and opcode == 0:
            self._subscribe()
        elif obj == _NOTIFICATION:
            self.idle = opcode == 0  # 0 = idled, 1 = resumed

    def _subscribe(self) -> None:
        if self._sock is None or not {"wl_seat", "ext_idle_notifier_v1"} <= set(self._globals):
            self.stop()
            return
        version = min(self._globals["ext_idle_notifier_v1"][1], 2)
        out = b""
        for interface, new_id, use in (
            ("wl_seat", _SEAT, 1),
            ("ext_idle_notifier_v1", _NOTIFIER, version),
        ):
            out += _message(
                _REGISTRY,
                0,
                struct.pack("=I", self._globals[interface][0])
                + _string(interface)
                + struct.pack("=II", use, new_id),
            )
        # Opcode 2 (v2) watches input only; opcode 1 is also held off by video players.
        out += _message(
            _NOTIFIER,
            2 if version >= 2 else 1,
            struct.pack("=III", _NOTIFICATION, int(self.timeout_s * 1000), _SEAT),
        )
        try:
            self._sock.sendall(out)
        except OSError:
            self.stop()


def qdbus_command() -> str:
    """Qt 6's qdbus: `qdbus6` (Arch, openSUSE), `qdbus-qt6` (Fedora) or `qdbus` (Debian, Ubuntu)."""
    for name in ("qdbus6", "qdbus-qt6", "qdbus"):
        if shutil.which(name):
            return name
    return "qdbus6"


async def _output(*argv: str) -> str:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        out, _ = await asyncio.wait_for(proc.communicate(), 5.0)
    except (OSError, asyncio.TimeoutError):
        return ""
    return out.decode(errors="ignore").strip() if proc.returncode == 0 else ""


async def video_playing() -> bool:
    """True when a browser or video player reports it is playing."""
    for line in (await _output(qdbus_command())).splitlines():
        service = line.strip()
        if not service.startswith("org.mpris.MediaPlayer2."):
            continue
        if not any(name in service.lower() for name in VIDEO_PLAYERS):
            continue
        status = await _output(
            qdbus_command(), service, "/org/mpris/MediaPlayer2",
            "org.mpris.MediaPlayer2.Player.PlaybackStatus",
        )
        if status == "Playing":
            return True
    return False


async def run_fullscreen_probe(script_path: Path) -> None:
    """Ask KWin to call `ReportFullscreen` on aurad once, for the active window."""
    script_path.write_text(KWIN_SCRIPT, encoding="utf-8")
    qdbus = qdbus_command()
    scripting = (qdbus, "org.kde.KWin", "/Scripting")
    await _output(*scripting, "org.kde.kwin.Scripting.unloadScript", KWIN_SCRIPT_NAME)
    script_id = await _output(
        *scripting, "org.kde.kwin.Scripting.loadScript", str(script_path), KWIN_SCRIPT_NAME
    )
    if script_id.isdigit():
        await _output(
            qdbus, "org.kde.KWin", f"/Scripting/Script{script_id}", "org.kde.kwin.Script.run"
        )
