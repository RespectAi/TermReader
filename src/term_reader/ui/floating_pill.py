"""Compact non-activating floating Read pill pinned to the top-right of Windows Terminal."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAction, QActionGroup
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QWidget,
)

from term_reader.config import CURATED_EDGE_VOICES, HIGHLIGHT_PRESETS
from term_reader.uia.win32_utils import (
    apply_no_activate,
    force_foreground_window,
    physical_rect_to_qt_logical,
)

PILL_QSS = """
QFrame#PillContainer {
    background-color: rgba(15, 23, 42, 232);
    border: 1px solid rgba(148, 163, 184, 85);
    border-radius: 15px;
}
QPushButton {
    background-color: transparent;
    color: #E2E8F0;
    border: none;
    border-radius: 9px;
    padding: 3px 7px;
    font-family: "Segoe UI", sans-serif;
    font-size: 11.5px;
    font-weight: 600;
}
QPushButton:hover {
    background-color: rgba(51, 65, 85, 200);
    color: #FFFFFF;
}
QPushButton:pressed {
    background-color: rgba(71, 85, 105, 220);
}
QPushButton#PrimaryBtn {
    background-color: rgba(14, 165, 233, 48);
    color: #7DD3FC;
    border: 1px solid rgba(56, 189, 248, 110);
    padding: 3px 10px;
}
QPushButton#PrimaryBtn:hover {
    background-color: rgba(14, 165, 233, 95);
    color: #FFFFFF;
}
QPushButton#StopBtn:hover {
    background-color: rgba(239, 68, 68, 130);
    color: #FFFFFF;
}
QPushButton#ChipBtn {
    background-color: rgba(245, 158, 11, 55);
    color: #FDE68A;
    border: 1px solid rgba(245, 158, 11, 130);
    padding: 2px 7px;
    font-size: 11px;
}
QPushButton#ChipBtn:hover {
    background-color: rgba(245, 158, 11, 110);
    color: #FFFFFF;
}
QPushButton#ArtifactBtn {
    background-color: rgba(16, 185, 129, 45);
    color: #6EE7B7;
    border: 1px solid rgba(16, 185, 129, 110);
    padding: 2px 7px;
    font-size: 11px;
}
QPushButton#ArtifactBtn:hover {
    background-color: rgba(16, 185, 129, 105);
    color: #FFFFFF;
}
QLabel#ProgressLbl {
    color: #94A3B8;
    font-family: "Segoe UI", sans-serif;
    font-size: 11px;
    padding: 0 4px;
}
QLabel#OfflineBadge {
    background-color: rgba(100, 116, 139, 90);
    color: #CBD5E1;
    border-radius: 7px;
    padding: 1px 6px;
    font-family: "Segoe UI", sans-serif;
    font-size: 10px;
    font-weight: 600;
}
"""


class FloatingPill(QWidget):
    """Floating dark-glass Read button & expandable control bar attached to Windows Terminal."""

    read_or_toggle_clicked = Signal()
    stop_clicked = Signal()
    prev_clicked = Signal()
    next_clicked = Signal()
    speed_cycle_clicked = Signal()
    smart_prose_toggled = Signal(bool)
    drawer_toggled = Signal()
    refollow_clicked = Signal()
    retry_online_clicked = Signal()
    artifact_clicked = Signal(str)
    voice_selected = Signal(str)
    preset_selected = Signal(str)
    auto_scroll_toggled = Signal(bool)
    live_append_toggled = Signal(bool)
    skip_thoughts_toggled = Signal(bool)
    pause_on_mic_toggled = Signal(bool)
    start_with_windows_toggled = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setStyleSheet(PILL_QSS)

        self._anchor_pane_phys: tuple[float, float, float, float] | None = None
        self._state = "idle"
        self._smart_prose = True
        self._skip_thoughts = True
        self._pause_on_mic = True
        self._auto_scroll = True
        self._live_append = True
        self._start_with_win = False
        self._current_voice = "en-GB-RyanNeural"
        self._current_preset = "amber_sky"
        self._artifact_path: str | None = None

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self._container = QFrame(self)
        self._container.setObjectName("PillContainer")
        outer.addWidget(self._container)

        row = QHBoxLayout(self._container)
        row.setContentsMargins(6, 4, 6, 4)
        row.setSpacing(2)

        # Primary Read / Play-Pause button
        self._btn_primary = QPushButton("▶ Read", self._container)
        self._btn_primary.setObjectName("PrimaryBtn")
        self._btn_primary.setToolTip("Read latest output or selection (Ctrl+Alt+R)")
        self._btn_primary.clicked.connect(self.read_or_toggle_clicked.emit)
        row.addWidget(self._btn_primary)

        # Active playback controls (hidden in idle state)
        self._btn_prev = QPushButton("⏮", self._container)
        self._btn_prev.setToolTip("Previous sentence")
        self._btn_prev.clicked.connect(self.prev_clicked.emit)
        row.addWidget(self._btn_prev)

        self._btn_next = QPushButton("⏭", self._container)
        self._btn_next.setToolTip("Next sentence")
        self._btn_next.clicked.connect(self.next_clicked.emit)
        row.addWidget(self._btn_next)

        self._btn_stop = QPushButton("■", self._container)
        self._btn_stop.setObjectName("StopBtn")
        self._btn_stop.setToolTip("Stop reading (Ctrl+Alt+S)")
        self._btn_stop.clicked.connect(self.stop_clicked.emit)
        row.addWidget(self._btn_stop)

        self._btn_speed = QPushButton("1.15×", self._container)
        self._btn_speed.setToolTip("Cycle reading speed")
        self._btn_speed.clicked.connect(self.speed_cycle_clicked.emit)
        row.addWidget(self._btn_speed)

        self._btn_mode = QPushButton("Prose", self._container)
        self._btn_mode.setToolTip("Toggle Smart Prose vs Read All")
        self._btn_mode.clicked.connect(self._on_mode_click)
        row.addWidget(self._btn_mode)

        self._lbl_progress = QLabel("", self._container)
        self._lbl_progress.setObjectName("ProgressLbl")
        row.addWidget(self._lbl_progress)

        self._btn_refollow = QPushButton("Follow", self._container)
        self._btn_refollow.setObjectName("ChipBtn")
        self._btn_refollow.setToolTip("Re-lock auto-scrolling to active spoken line")
        self._btn_refollow.clicked.connect(self.refollow_clicked.emit)
        row.addWidget(self._btn_refollow)

        self._btn_offline = QPushButton("Offline ↻", self._container)
        self._btn_offline.setObjectName("ChipBtn")
        self._btn_offline.setToolTip(
            "Using offline Windows OneCore voice — click to reconnect Online Neural voice now"
        )
        self._btn_offline.clicked.connect(self.retry_online_clicked.emit)
        row.addWidget(self._btn_offline)

        self._lbl_mic = QLabel("🎤 Mic paused", self._container)
        self._lbl_mic.setObjectName("OfflineBadge")
        self._lbl_mic.setStyleSheet(
            "background-color: rgba(239, 68, 68, 95); color: #FECACA; "
            "border-radius: 7px; padding: 1px 6px; font-size: 10px; font-weight: 600;"
        )
        self._lbl_mic.setToolTip("Auto-paused while microphone dictation is active — click ▶ to resume")
        row.addWidget(self._lbl_mic)

        self._btn_artifact = QPushButton("", self._container)
        self._btn_artifact.setObjectName("ArtifactBtn")
        self._btn_artifact.setToolTip("Open detected Markdown artifact in Reader Drawer")
        self._btn_artifact.clicked.connect(self._on_artifact_click)
        row.addWidget(self._btn_artifact)

        self._btn_drawer = QPushButton("📖", self._container)
        self._btn_drawer.setToolTip("Pop out Reader Drawer (Ctrl+Alt+D)")
        self._btn_drawer.clicked.connect(self.drawer_toggled.emit)
        row.addWidget(self._btn_drawer)

        self._btn_settings = QPushButton("⚙", self._container)
        self._btn_settings.setToolTip("Voice, highlight, and startup settings")
        self._btn_settings.clicked.connect(self._show_settings_menu)
        row.addWidget(self._btn_settings)

        for btn in self.findChildren(QPushButton):
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._apply_visibility_for_state()

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        try:
            apply_no_activate(int(self.winId()))
        except Exception:
            pass

    def sync_config(
        self,
        voice: str,
        speed: float,
        smart_prose: bool,
        preset: str,
        auto_scroll: bool,
        live_append: bool,
        start_with_win: bool,
        skip_thoughts: bool = True,
        pause_on_mic: bool = True,
    ) -> None:
        self._current_voice = voice
        self._btn_speed.setText(f"{speed:g}×")
        self._smart_prose = smart_prose
        self._skip_thoughts = skip_thoughts
        self._pause_on_mic = pause_on_mic
        self._btn_mode.setText("Prose" if smart_prose else "All")
        self._current_preset = preset
        self._auto_scroll = auto_scroll
        self._live_append = live_append
        self._start_with_win = start_with_win
        self._reanchor()

    def set_playback_state(self, state: str, current_idx: int = 0, total: int = 0) -> None:
        self._state = state
        if state == "playing":
            self._btn_primary.setText("⏸")
            self._btn_primary.setToolTip("Pause reading (Ctrl+Alt+R)")
        elif state == "paused":
            self._btn_primary.setText("▶")
            self._btn_primary.setToolTip("Resume reading (Ctrl+Alt+R)")
        elif state == "loading":
            self._btn_primary.setText("…")
            self._btn_primary.setToolTip("Synthesizing speech…")
        else:
            self._btn_primary.setText("▶ Read")
            self._btn_primary.setToolTip("Read latest output or selection (Ctrl+Alt+R)")

        if total > 0 and state in ("playing", "paused", "loading"):
            self._lbl_progress.setText(f"{current_idx + 1}/{total}")
        else:
            self._lbl_progress.setText("")

        self._apply_visibility_for_state()
        self._reanchor()

    def set_offline_badge(self, is_offline: bool) -> None:
        self._btn_offline.setVisible(is_offline and self._state in ("playing", "paused", "loading"))
        self._reanchor()

    def set_mic_paused_badge(self, mic_paused: bool) -> None:
        self._lbl_mic.setVisible(mic_paused and self._state == "paused")
        self._reanchor()

    def set_manual_scroll_paused(self, paused: bool) -> None:
        self._btn_refollow.setVisible(paused and self._state in ("playing", "paused", "loading"))
        self._reanchor()

    def set_detected_artifact(self, path: str | None) -> None:
        self._artifact_path = path
        if path:
            name = Path(path).name
            if len(name) > 20:
                name = name[:17] + "…"
            self._btn_artifact.setText(f"📄 {name}")
            self._btn_artifact.setToolTip(f"Open artifact: {path}")
            self._btn_artifact.setVisible(True)
        else:
            self._btn_artifact.setVisible(False)
        self._reanchor()

    def anchor_to_pane_physical(self, pane_rect: tuple[float, float, float, float]) -> None:
        self._anchor_pane_phys = pane_rect
        self._reanchor()

    def _apply_visibility_for_state(self) -> None:
        active = self._state in ("playing", "paused", "loading")
        self._btn_prev.setVisible(active)
        self._btn_next.setVisible(active)
        self._btn_stop.setVisible(active)
        self._btn_speed.setVisible(active)
        self._btn_mode.setVisible(active)
        self._lbl_progress.setVisible(active and bool(self._lbl_progress.text()))
        self._btn_settings.setVisible(True)
        self._btn_drawer.setVisible(True)
        if not active:
            self._btn_refollow.setVisible(False)
            self._btn_offline.setVisible(False)
            self._lbl_mic.setVisible(False)
        self._btn_artifact.setVisible(bool(self._artifact_path))

    def _reanchor(self) -> None:
        self.adjustSize()
        if self._anchor_pane_phys is None:
            return
        logical = physical_rect_to_qt_logical(*self._anchor_pane_phys)
        if logical.width() < 80 or logical.height() < 40:
            return
        w = self.sizeHint().width()
        h = self.sizeHint().height()
        # Pin cleanly in the top-right inside TermControl (leaving ~18px margin for scrollbar)
        x = int(round(logical.right() - w - 18))
        y = int(round(logical.top() + 8))
        # Clamp left edge inside pane
        min_x = int(round(logical.left() + 8))
        if x < min_x:
            x = min_x
        self.setGeometry(x, y, w, h)

    def _on_mode_click(self) -> None:
        self._smart_prose = not self._smart_prose
        self._btn_mode.setText("Prose" if self._smart_prose else "All")
        self.smart_prose_toggled.emit(self._smart_prose)

    def _on_artifact_click(self) -> None:
        if self._artifact_path:
            self.artifact_clicked.emit(self._artifact_path)

    def _show_settings_menu(self) -> None:
        # Use parent=None + foreground activation so clicking ANYWHERE outside the menu dismisses it!
        menu = QMenu(None)
        menu.setWindowFlags(
            Qt.WindowType.Popup
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        menu.setStyleSheet(
            """
            QMenu {
                background-color: #0F172A;
                color: #E2E8F0;
                border: 1px solid #334155;
                border-radius: 8px;
                padding: 4px;
                font-family: "Segoe UI", sans-serif;
                font-size: 12px;
            }
            QMenu::item {
                padding: 5px 18px 5px 10px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: #1E293B;
                color: #FFFFFF;
            }
            """
        )

        # Voice submenu
        voice_menu = menu.addMenu("Voice (Edge Neural)")
        vgroup = QActionGroup(voice_menu)
        vgroup.setExclusive(True)
        for vid, vlabel in CURATED_EDGE_VOICES:
            act = QAction(vlabel, voice_menu, checkable=True)
            act.setChecked(vid == self._current_voice)
            act.triggered.connect(lambda _chk, v=vid: self.voice_selected.emit(v))
            vgroup.addAction(act)
            voice_menu.addAction(act)

        # Highlight preset submenu
        preset_menu = menu.addMenu("Highlight Colors")
        pgroup = QActionGroup(preset_menu)
        pgroup.setExclusive(True)
        for pid, pinfo in HIGHLIGHT_PRESETS.items():
            act = QAction(pinfo["label"], preset_menu, checkable=True)
            act.setChecked(pid == self._current_preset)
            act.triggered.connect(lambda _chk, p=pid: self.preset_selected.emit(p))
            pgroup.addAction(act)
            preset_menu.addAction(act)

        menu.addSeparator()

        act_thoughts = QAction("Skip agent thoughts (verbose mode)", menu, checkable=True)
        act_thoughts.setChecked(self._skip_thoughts)
        act_thoughts.triggered.connect(
            lambda _chk=False, a=act_thoughts: self.skip_thoughts_toggled.emit(a.isChecked())
        )
        menu.addAction(act_thoughts)

        act_mic = QAction("Auto-pause when mic / dictation active", menu, checkable=True)
        act_mic.setChecked(self._pause_on_mic)
        act_mic.triggered.connect(
            lambda _chk=False, a=act_mic: self.pause_on_mic_toggled.emit(a.isChecked())
        )
        menu.addAction(act_mic)

        act_scroll = QAction("Auto-scroll terminal", menu, checkable=True)
        act_scroll.setChecked(self._auto_scroll)
        act_scroll.triggered.connect(
            lambda _chk=False, a=act_scroll: self.auto_scroll_toggled.emit(a.isChecked())
        )
        menu.addAction(act_scroll)

        act_live = QAction("Live-append streaming output", menu, checkable=True)
        act_live.setChecked(self._live_append)
        act_live.triggered.connect(
            lambda _chk=False, a=act_live: self.live_append_toggled.emit(a.isChecked())
        )
        menu.addAction(act_live)

        act_startup = QAction("Start with Windows", menu, checkable=True)
        act_startup.setChecked(self._start_with_win)
        act_startup.triggered.connect(
            lambda _chk=False, a=act_startup: self.start_with_windows_toggled.emit(a.isChecked())
        )
        menu.addAction(act_startup)

        pos = self._btn_settings.mapToGlobal(self._btn_settings.rect().bottomRight())
        # Activate menu window on Windows so OS immediately dismisses it on any outside click
        menu.popup(pos)
        force_foreground_window(int(menu.winId()))
        menu.activateWindow()
        self._active_menu = menu
