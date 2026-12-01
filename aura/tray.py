"""System tray icon & lightweight PySide6 popover UI for Aura."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import signal as posix_signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from dbus_fast.aio import MessageBus
from PySide6.QtCore import QEvent, QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QCursor,
    QDesktopServices,
    QGuiApplication,
    QIcon,
    QPainter,
    QPainterPath,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSpinBox,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from aura.paths import get_paths

LOG = logging.getLogger("aura-tray")

DBUS_NAME = "io.aura.Daemon"
DBUS_PATH = "/io/aura/Daemon"
DBUS_IFACE = "io.aura.Daemon"


class DaemonBridge(QObject):
    """Background asyncio D-Bus client thread emitting Qt signals on state updates."""

    stateReceived = Signal(dict)
    callCompleted = Signal(str, dict)
    daemonOffline = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._cmd_queue: queue.Queue[tuple[str, tuple[Any, ...], str]] = queue.Queue()
        self._stop = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake_async: asyncio.Event | None = None
        self._thread = threading.Thread(target=self._run_thread, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop = True
        if self._loop and self._wake_async:
            self._loop.call_soon_threadsafe(self._wake_async.set)
        self._thread.join(timeout=2.0)

    def call(self, method_name: str, *args: Any, tag: str = "") -> None:
        self._cmd_queue.put((method_name, args, tag or method_name))
        if self._loop and self._wake_async:
            self._loop.call_soon_threadsafe(self._wake_async.set)

    def _run_thread(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._wake_async = asyncio.Event()
        try:
            self._loop.run_until_complete(self._async_loop())
        finally:
            self._loop.close()

    async def _async_loop(self) -> None:
        while not self._stop:
            bus: MessageBus | None = None
            try:
                bus = await MessageBus().connect()
                intro = await bus.introspect(DBUS_NAME, DBUS_PATH)
                obj = bus.get_proxy_object(DBUS_NAME, DBUS_PATH, intro)
                iface = obj.get_interface(DBUS_IFACE)

                def on_state_changed(raw: str) -> None:
                    try:
                        self.stateReceived.emit(json.loads(raw))
                    except Exception:
                        pass

                iface.on_state_changed(on_state_changed)
                init_raw = await iface.call_get_state()
                self.stateReceived.emit(json.loads(init_raw))

                while not self._stop:
                    while not self._cmd_queue.empty():
                        method_name, args, tag = self._cmd_queue.get_nowait()
                        try:
                            fn = getattr(iface, f"call_{method_name}")
                            res_raw = await fn(*args)
                            data = json.loads(res_raw) if isinstance(res_raw, str) else {}
                            if isinstance(data, dict):
                                if "active_theme" in data:
                                    self.stateReceived.emit(data)
                                elif isinstance(data.get("state"), dict):
                                    self.stateReceived.emit(data["state"])
                                self.callCompleted.emit(tag, data)
                        except Exception as exc:
                            self.callCompleted.emit(tag, {"ok": False, "error": str(exc)})

                    self._wake_async.clear()
                    try:
                        await asyncio.wait_for(self._wake_async.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        pass
            except Exception as exc:
                self.daemonOffline.emit(str(exc))
                await asyncio.sleep(2.5)
            finally:
                if bus is not None:
                    try:
                        bus.disconnect()
                    except Exception:
                        pass


def _rounded_pixmap(path: str, width: int, height: int, radius: int = 10) -> QPixmap:
    pix = QPixmap(path)
    if pix.isNull():
        return QPixmap()
    scaled = pix.scaled(
        width,
        height,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    x_off = max(0, (scaled.width() - width) // 2)
    y_off = max(0, (scaled.height() - height) // 2)
    cropped = scaled.copy(x_off, y_off, width, height)

    out = QPixmap(width, height)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    clip = QPainterPath()
    clip.addRoundedRect(0, 0, width, height, radius, radius)
    painter.setClipPath(clip)
    painter.drawPixmap(0, 0, cropped)
    painter.end()
    return out


class FlowPillContainer(QWidget):
    """Simple multi-row theme pill container."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._main = QVBoxLayout(self)
        self._main.setContentsMargins(0, 0, 0, 0)
        self._main.setSpacing(6)
        self._rows: list[QHBoxLayout] = []

    def clear_pills(self) -> None:
        while self._main.count():
            item = self._main.takeAt(0)
            if item.layout():
                sub = item.layout()
                while sub.count():
                    child = sub.takeAt(0)
                    if child.widget():
                        child.widget().deleteLater()
        self._rows.clear()

    def set_pills(self, widgets: list[QWidget], per_row: int = 3) -> None:
        self.clear_pills()
        row: QHBoxLayout | None = None
        for idx, w in enumerate(widgets):
            if idx % per_row == 0:
                row = QHBoxLayout()
                row.setContentsMargins(0, 0, 0, 0)
                row.setSpacing(6)
                self._main.addLayout(row)
                self._rows.append(row)
            assert row is not None
            row.addWidget(w)
        if row is not None:
            row.addStretch(1)


class SettingsDialog(QDialog):
    """Settings dialog for rotation interval, fade, Ollama, local dirs, and KWallet keys."""

    def __init__(self, bridge: DaemonBridge, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.bridge = bridge
        self.setWindowTitle("Aura Settings")
        self.setMinimumWidth(420)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(1, 1440)
        self.interval_spin.setSuffix(" min")

        self.fade_spin = QSpinBox()
        self.fade_spin.setRange(200, 8000)
        self.fade_spin.setSingleStep(200)
        self.fade_spin.setSuffix(" ms")

        self.ollama_check = QCheckBox("Use local Ollama for smart theme query expansion")
        self.gtk4_check = QCheckBox("Sync GTK4 accent color CSS")
        self.alacritty_check = QCheckBox("Write Alacritty color snippet")
        self.konsole_check = QCheckBox("Write Konsole colorscheme")
        self.local_dirs_edit = QLineEdit()
        self.local_dirs_edit.setPlaceholderText("~/Pictures/Wallpapers")

        form.addRow("Change every:", self.interval_spin)
        form.addRow("Crossfade duration:", self.fade_spin)
        form.addRow("Local folders (comma):", self.local_dirs_edit)
        form.addRow("", self.ollama_check)
        form.addRow("", self.gtk4_check)
        form.addRow("", self.alacritty_check)
        form.addRow("", self.konsole_check)
        layout.addLayout(form)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(sep)

        keys_title = QLabel("Optional API Keys (stored securely in KWallet)")
        keys_title.setStyleSheet("font-weight: bold;")
        layout.addWidget(keys_title)

        self.key_edits: dict[str, QLineEdit] = {}
        keys_form = QFormLayout()
        for prov in ("unsplash", "pexels", "pixabay", "wallhaven"):
            row_w = QWidget()
            row_l = QHBoxLayout(row_w)
            row_l.setContentsMargins(0, 0, 0, 0)
            edit = QLineEdit()
            edit.setEchoMode(QLineEdit.EchoMode.Password)
            edit.setPlaceholderText("Paste key to store / update")
            save_btn = QPushButton("Save")
            del_btn = QPushButton("Clear")
            save_btn.clicked.connect(
                lambda _=False, p=prov, e=edit: self._save_key(p, e)
            )
            del_btn.clicked.connect(lambda _=False, p=prov, e=edit: self._clear_key(p, e))
            row_l.addWidget(edit, 1)
            row_l.addWidget(save_btn)
            row_l.addWidget(del_btn)
            self.key_edits[prov] = edit
            keys_form.addRow(f"{prov.title()}:", row_w)
        layout.addLayout(keys_form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._on_save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.bridge.callCompleted.connect(self._on_call_result)
        self.bridge.call("get_config", tag="settings_config")
        self.bridge.call("get_provider_status", tag="settings_providers")

    def _save_key(self, provider: str, edit: QLineEdit) -> None:
        val = edit.text().strip()
        if val:
            self.bridge.call("set_api_key", provider, val, tag="settings_providers")
            edit.clear()

    def _clear_key(self, provider: str, edit: QLineEdit) -> None:
        self.bridge.call("set_api_key", provider, "", tag="settings_providers")
        edit.clear()

    def _on_call_result(self, tag: str, data: dict[str, Any]) -> None:
        if tag == "settings_config" and "interval_minutes" in data:
            self.interval_spin.setValue(int(data.get("interval_minutes", 60)))
            self.fade_spin.setValue(int(data.get("fade_duration_ms", 1800)))
            self.ollama_check.setChecked(bool(data.get("ollama_enabled", True)))
            self.gtk4_check.setChecked(bool(data.get("sync_gtk4_accent", True)))
            self.alacritty_check.setChecked(bool(data.get("sync_alacritty", False)))
            self.konsole_check.setChecked(bool(data.get("sync_konsole", False)))
            dirs = data.get("local_wallpaper_dirs") or []
            self.local_dirs_edit.setText(", ".join(str(d) for d in dirs))
        elif tag == "settings_providers":
            for p in data.get("providers") or []:
                edit = self.key_edits.get(str(p.get("name")))
                if edit is not None:
                    edit.setPlaceholderText(
                        "Stored in KWallet (enter to replace)"
                        if p.get("has_key")
                        else "Optional API key (not set)"
                    )

    def _on_save(self) -> None:
        dirs = [d.strip() for d in self.local_dirs_edit.text().split(",") if d.strip()]
        patch = {
            "interval_minutes": self.interval_spin.value(),
            "fade_duration_ms": self.fade_spin.value(),
            "ollama_enabled": self.ollama_check.isChecked(),
            "sync_gtk4_accent": self.gtk4_check.isChecked(),
            "sync_alacritty": self.alacritty_check.isChecked(),
            "sync_konsole": self.konsole_check.isChecked(),
            "local_wallpaper_dirs": dirs or ["~/Pictures/Wallpapers"],
        }
        self.bridge.call("update_config", json.dumps(patch), tag="update_config")
        self.accept()


class AuraPopover(QWidget):
    """Compact native-themed KDE Plasma popover for Aura wallpaper & theme controls."""

    def __init__(self, bridge: DaemonBridge) -> None:
        super().__init__(
            None,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.bridge = bridge
        self._state: dict[str, Any] = {}
        self._modal_open = False
        self._last_thumb_path = ""
        self.setFixedWidth(488)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 14, 14, 14)
        outer.setSpacing(10)

        # Header row
        hdr = QHBoxLayout()
        title_lbl = QLabel("Aura")
        title_lbl.setStyleSheet("font-size: 15pt; font-weight: 700;")
        self.solar_lbl = QLabel("Solar: Auto")
        self.solar_lbl.setStyleSheet("font-size: 11pt; opacity: 0.85;")
        self.countdown_lbl = QLabel("Next: --")
        self.countdown_lbl.setStyleSheet("font-size: 11pt; opacity: 0.85;")
        hdr.addWidget(title_lbl)
        hdr.addStretch(1)
        hdr.addWidget(self.solar_lbl)
        hdr.addWidget(QLabel("·"))
        hdr.addWidget(self.countdown_lbl)
        outer.addLayout(hdr)

        # Wallpaper thumbnail
        self.thumb_lbl = QLabel("Waiting for first wallpaper...")
        self.thumb_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb_lbl.setFixedSize(460, 258)
        self.thumb_lbl.setStyleSheet(
            "border-radius: 10px; background-color: rgba(128, 128, 128, 0.14); font-size: 12pt;"
        )
        outer.addWidget(self.thumb_lbl)

        # Attribution + palette swatch row
        info_row = QHBoxLayout()
        info_col = QVBoxLayout()
        info_col.setSpacing(2)
        self.wp_title_lbl = QLabel("—")
        self.wp_title_lbl.setStyleSheet("font-weight: 600; font-size: 13pt;")
        self.wp_title_lbl.setWordWrap(False)
        self.wp_meta_lbl = QLabel("")
        self.wp_meta_lbl.setStyleSheet("font-size: 11pt; opacity: 0.85;")
        self.wp_meta_lbl.setOpenExternalLinks(True)
        info_col.addWidget(self.wp_title_lbl)
        info_col.addWidget(self.wp_meta_lbl)
        info_row.addLayout(info_col, 1)

        self.swatch_box = QHBoxLayout()
        self.swatch_box.setSpacing(4)
        info_row.addLayout(self.swatch_box)
        outer.addLayout(info_row)

        # Thumbs up/down + written reason
        fb_row = QHBoxLayout()
        self.up_btn = QPushButton("👍 Like")
        self.up_btn.setToolTip("Like & keep in favorites (chance to reappear)")
        self.down_btn = QPushButton("👎 Dislike")
        self.down_btn.setToolTip("Never show again & skip")
        self.reason_edit = QLineEdit()
        self.reason_edit.setPlaceholderText("Why? (optional note for learning)")
        self.up_btn.clicked.connect(lambda: self._submit_vote(1))
        self.down_btn.clicked.connect(lambda: self._submit_vote(-1))
        self.reason_edit.returnPressed.connect(lambda: self._submit_vote(1))
        fb_row.addWidget(self.up_btn)
        fb_row.addWidget(self.down_btn)
        fb_row.addWidget(self.reason_edit, 1)
        outer.addLayout(fb_row)

        # Steer current theme input
        steer_row = QHBoxLayout()
        self.steer_edit = QLineEdit()
        self.steer_edit.setPlaceholderText("Steer current theme: e.g. more snow peaks, no people...")
        self.steer_go_btn = QPushButton("Steer")
        self.steer_go_btn.clicked.connect(self._submit_steer)
        self.steer_edit.returnPressed.connect(self._submit_steer)
        steer_row.addWidget(self.steer_edit, 1)
        steer_row.addWidget(self.steer_go_btn)
        outer.addLayout(steer_row)

        # Theme prompt bar + Pills
        prompt_row = QHBoxLayout()
        self.theme_edit = QLineEdit()
        self.theme_edit.setPlaceholderText("New theme: skiing, cyberpunk, dogs...")
        self.theme_go_btn = QPushButton("Apply")
        self.theme_go_btn.clicked.connect(self._submit_theme)
        self.theme_edit.returnPressed.connect(self._submit_theme)
        prompt_row.addWidget(self.theme_edit, 1)
        prompt_row.addWidget(self.theme_go_btn)
        outer.addLayout(prompt_row)

        self.pills_container = FlowPillContainer()
        outer.addWidget(self.pills_container)

        self.notice_lbl = QLabel("")
        self.notice_lbl.setStyleSheet("font-size: 11px; color: palette(highlight);")
        self.notice_lbl.setWordWrap(True)
        self.notice_lbl.hide()
        outer.addWidget(self.notice_lbl)

        # Footer controls
        foot = QHBoxLayout()
        self.next_btn = QPushButton("⏭ Next")
        self.pause_btn = QPushButton("⏸ Pause")
        self.tint_combo = QComboBox()
        self.tint_combo.addItems(["Off", "Subtle", "Balanced"])
        self.solar_combo = QComboBox()
        self.solar_combo.addItems(["Auto", "Light", "Dark"])
        self.settings_btn = QPushButton("⚙")
        self.settings_btn.setToolTip("Aura Settings & API Keys")

        self.next_btn.clicked.connect(lambda: self.bridge.call("next_wallpaper", True))
        self.pause_btn.clicked.connect(self._toggle_pause)
        self.tint_combo.currentTextChanged.connect(self._on_tint_changed)
        self.solar_combo.currentTextChanged.connect(self._on_solar_changed)
        self.settings_btn.clicked.connect(self._open_settings)

        foot.addWidget(self.next_btn)
        foot.addWidget(self.pause_btn)
        foot.addWidget(self.tint_combo)
        foot.addWidget(self.solar_combo)
        foot.addWidget(self.settings_btn)
        outer.addLayout(foot)

        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(15000)
        self._tick_timer.timeout.connect(self._refresh_countdown)
        self._tick_timer.start()

    def event(self, ev: QEvent) -> bool:
        if ev.type() == QEvent.Type.WindowDeactivate and not self._modal_open:
            self.hide()
        return super().event(ev)

    def paintEvent(self, ev) -> None:
        super().paintEvent(ev)
        p = QPainter(self)
        p.setPen(self.palette().mid().color())
        p.drawRect(0, 0, self.width() - 1, self.height() - 1)

    def show_near_cursor(self) -> None:
        self.adjustSize()
        pos = QCursor.pos()
        screen = QGuiApplication.screenAt(pos) or QGuiApplication.primaryScreen()
        geo = screen.availableGeometry()
        x = max(geo.left() + 8, min(pos.x() - self.width() // 2, geo.right() - self.width() - 8))
        if pos.y() > geo.center().y():
            y = max(geo.top() + 8, geo.bottom() - self.height() - 12)
        else:
            y = min(geo.bottom() - self.height() - 8, geo.top() + 12)
        self.move(x, y)
        self.show()
        self.raise_()
        self.activateWindow()

    def _submit_vote(self, vote: int) -> None:
        reason = self.reason_edit.text().strip()
        self.bridge.call("vote", vote, reason)
        self.reason_edit.clear()

    def _submit_steer(self) -> None:
        txt = self.steer_edit.text().strip()
        if not txt:
            return
        self.bridge.call("steer_theme", txt)
        self.steer_edit.clear()

    def _submit_theme(self) -> None:
        txt = self.theme_edit.text().strip()
        if not txt:
            return
        self.bridge.call("set_theme", txt)
        self.theme_edit.clear()

    def _toggle_pause(self) -> None:
        paused = bool(self._state.get("paused"))
        self.bridge.call("set_paused", 0 if paused else 60)

    def _on_tint_changed(self, text: str) -> None:
        val = text.lower()
        if val != (self._state.get("tint_strength") or "subtle"):
            self.bridge.call("set_tint_strength", val)

    def _on_solar_changed(self, text: str) -> None:
        val = text.lower()
        cur = ((self._state.get("solar") or {}).get("mode") or "auto")
        if val != cur:
            self.bridge.call("set_solar_mode", val)

    def _show_theme_pill_menu(self, btn: QPushButton, pos, slug: str, name: str) -> None:
        menu = QMenu(btn)
        del_act = menu.addAction(f"Delete '{name}'")
        chosen = menu.exec(btn.mapToGlobal(pos))
        if chosen == del_act:
            self.bridge.call("delete_theme", slug)

    def _open_settings(self) -> None:
        self._modal_open = True
        try:
            dlg = SettingsDialog(self.bridge, self)
            dlg.exec()
        finally:
            self._modal_open = False

    def _refresh_countdown(self) -> None:
        if not self._state:
            return
        if self._state.get("paused"):
            self.countdown_lbl.setText("Paused")
            return
        next_rot = float(self._state.get("next_rotation_at") or 0)
        mins = max(0, int((next_rot - time.time()) // 60))
        self.countdown_lbl.setText(f"Next in {mins}m" if mins > 0 else "Rotating…")

    def update_state(self, state: dict[str, Any]) -> None:
        self._state = state
        active_theme = state.get("active_theme") or {}
        can_steer = active_theme.get("kind") != "favorites"
        self.steer_edit.setEnabled(can_steer)
        self.steer_go_btn.setEnabled(can_steer)
        self.steer_edit.setPlaceholderText(
            f"Steer '{active_theme.get('name', 'theme')}': e.g. more snow peaks, no people..."
            if can_steer
            else "Switch to custom or Discover theme to steer"
        )
        solar = state.get("solar") or {}
        phase = str(solar.get("phase") or "day").title()
        mode_lbl = "Dark" if solar.get("is_dark") else "Light"
        self.solar_lbl.setText(f"{phase} · {mode_lbl} ({solar.get('next_transition_label', '')})")
        self._refresh_countdown()

        self.pause_btn.setText("▶ Resume" if state.get("paused") else "⏸ Pause")

        self.tint_combo.blockSignals(True)
        self.tint_combo.setCurrentText(str(state.get("tint_strength") or "subtle").title())
        self.tint_combo.blockSignals(False)

        self.solar_combo.blockSignals(True)
        self.solar_combo.setCurrentText(str(solar.get("mode") or "auto").title())
        self.solar_combo.blockSignals(False)

        wp = state.get("current_wallpaper")
        if wp:
            title = str(wp.get("title") or "Untitled")
            if len(title) > 42:
                title = title[:39].rstrip() + "..."
            self.wp_title_lbl.setText(title)
            src_url = str(wp.get("source_url") or "")
            author = str(wp.get("author") or wp.get("source") or "")
            lic = str(wp.get("license") or "")
            if src_url:
                self.wp_meta_lbl.setText(
                    f'<a href="{src_url}">{author} · {wp.get("source")}</a> ({lic})'
                )
            else:
                self.wp_meta_lbl.setText(f"{author} · {wp.get('source')}")
            upvotes = int(wp.get("upvotes") or 0)
            self.up_btn.setText(f"👍 {upvotes}" if upvotes > 0 else "👍 Like")

            img_path = str(wp.get("path") or "")
            if img_path and img_path != self._last_thumb_path and Path(img_path).exists():
                pix = _rounded_pixmap(img_path, 460, 258, 10)
                if not pix.isNull():
                    self.thumb_lbl.setPixmap(pix)
                    self._last_thumb_path = img_path

            # Update swatch dots
            while self.swatch_box.count():
                item = self.swatch_box.takeAt(0)
                if item.widget():
                    item.widget().deleteLater()
            swatches = ((wp.get("palette") or {}).get("swatches_hex")) or []
            for hex_col in swatches[:5]:
                dot = QLabel()
                dot.setFixedSize(12, 12)
                dot.setStyleSheet(
                    f"background-color: {hex_col}; border-radius: 6px; border: 1px solid rgba(128,128,128,0.4);"
                )
                self.swatch_box.addWidget(dot)
        else:
            self.wp_title_lbl.setText("No active wallpaper")
            self.wp_meta_lbl.setText("")
            self.up_btn.setText("👍 Like")

        # Update theme pills
        pill_widgets: list[QWidget] = []
        for t in state.get("themes") or []:
            kind = t.get("kind")
            prefix = "★ " if kind == "favorites" else ("✦ " if kind == "discover" else "")
            btn = QPushButton(f"{prefix}{t.get('name')}")
            btn.setCheckable(True)
            btn.setChecked(bool(t.get("is_active")))
            slug = str(t.get("slug"))
            btn.clicked.connect(lambda _=False, s=slug: self.bridge.call("set_theme", s))
            if kind == "custom":
                btn.setToolTip(f"Prompt: {t.get('prompt')}\nRight-click to delete theme")
                btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
                btn.customContextMenuRequested.connect(
                    lambda pos, b=btn, s=slug, nm=str(t.get("name")): self._show_theme_pill_menu(b, pos, s, nm)
                )
            pill_widgets.append(btn)
        self.pills_container.set_pills(pill_widgets, per_row=3)

        err = str(state.get("last_error") or "").strip()
        if err:
            self.notice_lbl.setText(err)
            self.notice_lbl.show()
        else:
            self.notice_lbl.hide()


class AuraTrayApp:
    """KDE StatusNotifierItem tray integration and menu orchestration."""

    def __init__(self, app: QApplication) -> None:
        self.app = app
        self.paths = get_paths()
        self.bridge = DaemonBridge()
        self.popover = AuraPopover(self.bridge)
        self._state: dict[str, Any] = {}

        icon_path = self.paths.assets_dir / "aura-symbolic.svg"
        icon = QIcon(str(icon_path)) if icon_path.exists() else QIcon.fromTheme("preferences-desktop-wallpaper")
        icon.setIsMask(True)

        self.tray = QSystemTrayIcon(icon, self.app)
        self.tray.setToolTip("Aura Adaptive Wallpaper")
        self.menu = QMenu()
        self.tray.setContextMenu(self.menu)

        self.tray.activated.connect(self._on_activated)
        self.bridge.stateReceived.connect(self._on_state)
        self.bridge.daemonOffline.connect(self._on_offline)
        self.bridge.start()
        self._rebuild_menu()
        self.tray.show()

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            if self.popover.isVisible():
                self.popover.hide()
            else:
                self.popover.show_near_cursor()
        elif reason == QSystemTrayIcon.ActivationReason.MiddleClick:
            self.bridge.call("next_wallpaper", True)

    def _on_offline(self, err: str) -> None:
        self.tray.setToolTip(f"Aura (daemon offline: {err})")

    def _on_state(self, state: dict[str, Any]) -> None:
        self._state = state
        self.popover.update_state(state)
        wp = state.get("current_wallpaper") or {}
        theme = state.get("active_theme") or {}
        solar = state.get("solar") or {}
        tip = f"Aura — {theme.get('name', 'Theme')} ({solar.get('phase', 'day')})\n{wp.get('title', 'Ready')}"
        self.tray.setToolTip(tip)
        self._rebuild_menu()

    def _rebuild_menu(self) -> None:
        self.menu.clear()
        wp = self._state.get("current_wallpaper")
        theme = self._state.get("active_theme") or {}
        header = self.menu.addAction(
            f"{theme.get('name', 'Aura')}: {wp.get('title', 'Ready')[:36]}"
            if wp
            else "Aura Wallpaper Engine"
        )
        header.setEnabled(False)
        self.menu.addSeparator()

        up_act = self.menu.addAction("👍 Thumbs Up")
        up_act.triggered.connect(lambda: self.bridge.call("vote", 1, ""))
        down_act = self.menu.addAction("👎 Thumbs Down & Skip")
        down_act.triggered.connect(lambda: self.bridge.call("vote", -1, ""))
        next_act = self.menu.addAction("⏭ Next Wallpaper")
        next_act.triggered.connect(lambda: self.bridge.call("next_wallpaper", True))

        self.menu.addSeparator()
        themes_menu = self.menu.addMenu("Themes")
        for t in self._state.get("themes") or []:
            kind = t.get("kind")
            prefix = "★ " if kind == "favorites" else ("✦ " if kind == "discover" else "")
            act = themes_menu.addAction(f"{prefix}{t.get('name')}")
            act.setCheckable(True)
            act.setChecked(bool(t.get("is_active")))
            slug = str(t.get("slug"))
            act.triggered.connect(lambda _=False, s=slug: self.bridge.call("set_theme", s))
        themes_menu.addSeparator()
        new_theme_act = themes_menu.addAction("+ New Theme Prompt…")
        new_theme_act.triggered.connect(self._prompt_new_theme)

        solar_menu = self.menu.addMenu("Solar Mode")
        cur_mode = ((self._state.get("solar") or {}).get("mode") or "auto")
        for m_id, m_lbl in (("auto", "Auto (Follow Sun)"), ("light", "Light"), ("dark", "Dark")):
            act = solar_menu.addAction(m_lbl)
            act.setCheckable(True)
            act.setChecked(cur_mode == m_id)
            act.triggered.connect(lambda _=False, m=m_id: self.bridge.call("set_solar_mode", m))

        tint_menu = self.menu.addMenu("Theme Tint")
        cur_tint = self._state.get("tint_strength") or "subtle"
        for t_id, t_lbl in (("off", "Off (Accent Only)"), ("subtle", "Subtle"), ("balanced", "Balanced")):
            act = tint_menu.addAction(t_lbl)
            act.setCheckable(True)
            act.setChecked(cur_tint == t_id)
            act.triggered.connect(lambda _=False, s=t_id: self.bridge.call("set_tint_strength", s))

        paused = bool(self._state.get("paused"))
        pause_act = self.menu.addAction("▶ Resume" if paused else "⏸ Pause 1 Hour")
        pause_act.triggered.connect(
            lambda: self.bridge.call("set_paused", 0 if paused else 60)
        )

        self.menu.addSeparator()
        open_act = self.menu.addAction("Open Controls…")
        open_act.triggered.connect(self.popover.show_near_cursor)
        restore_act = self.menu.addAction("Restore Original Desktop")
        restore_act.triggered.connect(lambda: self.bridge.call("restore_desktop"))
        quit_act = self.menu.addAction("Quit Tray")
        quit_act.triggered.connect(self.app.quit)

    def _prompt_new_theme(self) -> None:
        text, ok = QInputDialog.getText(
            None,
            "New Aura Theme",
            "Enter a theme prompt (e.g. skiing, mountains, cyberpunk, dogs):",
        )
        if ok and text.strip():
            self.bridge.call("set_theme", text.strip())

    def shutdown(self) -> None:
        self.bridge.stop()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("Aura")

    tray_app = AuraTrayApp(app)
    app.aboutToQuit.connect(tray_app.shutdown)

    # Allow clean SIGINT/SIGTERM exit under Qt
    timer = QTimer()
    timer.start(250)
    timer.timeout.connect(lambda: None)
    posix_signal.signal(posix_signal.SIGINT, lambda *_: app.quit())
    posix_signal.signal(posix_signal.SIGTERM, lambda *_: app.quit())

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
