"""System tray icon and context menu for TermReader."""

from __future__ import annotations

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from term_reader.config import CURATED_EDGE_VOICES, SPEED_STEPS


def build_tray_icon() -> QIcon:
    """Render a crisp 64x64 vector-style sky-blue waveform badge icon."""
    size = 64
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    # Background circle
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#0284C7"))
    p.drawRoundedRect(4, 4, size - 8, size - 8, 16, 16)

    # Terminal prompt chevron + soundwave bars
    pen = QPen(QColor("#FFFFFF"), 4.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    # '>' prompt glyph on left
    p.drawLine(15, 22, 26, 32)
    p.drawLine(26, 32, 15, 42)
    # 3 waveform bars on right
    p.drawLine(35, 26, 35, 38)
    p.drawLine(43, 19, 43, 45)
    p.drawLine(51, 25, 51, 39)
    p.end()
    return QIcon(pm)


class TrayController(QObject):
    """Manages the Windows system tray icon and quick actions."""

    read_clicked = Signal()
    stop_clicked = Signal()
    toggle_drawer_clicked = Signal()
    open_artifact_clicked = Signal()
    smart_prose_toggled = Signal(bool)
    voice_selected = Signal(str)
    speed_selected = Signal(float)
    start_with_windows_toggled = Signal(bool)
    quit_clicked = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._tray = QSystemTrayIcon(build_tray_icon(), self)
        self._tray.setToolTip("TermReader — Universal Windows Terminal Reader (Ctrl+Alt+R)")
        self._menu = QMenu()
        self._tray.setContextMenu(self._menu)
        self._tray.activated.connect(self._on_activated)

        self._act_prose: QAction | None = None
        self._act_startup: QAction | None = None
        self._voice_actions: dict[str, QAction] = {}
        self._speed_actions: dict[float, QAction] = {}
        self._build_menu()

    def _build_menu(self) -> None:
        act_read = QAction("Read Active Terminal (Ctrl+Alt+R)", self._menu)
        act_read.triggered.connect(self.read_clicked.emit)
        self._menu.addAction(act_read)

        act_stop = QAction("Stop Reading (Ctrl+Alt+S)", self._menu)
        act_stop.triggered.connect(self.stop_clicked.emit)
        self._menu.addAction(act_stop)

        act_drawer = QAction("Toggle Reader Drawer (Ctrl+Alt+D)", self._menu)
        act_drawer.triggered.connect(self.toggle_drawer_clicked.emit)
        self._menu.addAction(act_drawer)

        act_open = QAction("Open Markdown Artifact…", self._menu)
        act_open.triggered.connect(self.open_artifact_clicked.emit)
        self._menu.addAction(act_open)

        self._menu.addSeparator()

        self._act_prose = QAction("Smart Prose Mode", self._menu, checkable=True)
        self._act_prose.setChecked(True)
        self._act_prose.triggered.connect(
            lambda _chk=False, a=self._act_prose: self.smart_prose_toggled.emit(a.isChecked())
        )
        self._menu.addAction(self._act_prose)

        # Voice submenu
        vmenu = self._menu.addMenu("Voice")
        vgroup = QActionGroup(vmenu)
        vgroup.setExclusive(True)
        for vid, vlabel in CURATED_EDGE_VOICES:
            act = QAction(vlabel, vmenu, checkable=True)
            act.triggered.connect(lambda _chk, v=vid: self.voice_selected.emit(v))
            vgroup.addAction(act)
            vmenu.addAction(act)
            self._voice_actions[vid] = act

        # Speed submenu
        smenu = self._menu.addMenu("Speed")
        sgroup = QActionGroup(smenu)
        sgroup.setExclusive(True)
        for sp in SPEED_STEPS:
            act = QAction(f"{sp:g}×", smenu, checkable=True)
            act.triggered.connect(lambda _chk, s=sp: self.speed_selected.emit(s))
            sgroup.addAction(act)
            smenu.addAction(act)
            self._speed_actions[sp] = act

        self._act_startup = QAction("Start with Windows", self._menu, checkable=True)
        self._act_startup.triggered.connect(
            lambda _chk=False, a=self._act_startup: self.start_with_windows_toggled.emit(
                a.isChecked()
            )
        )
        self._menu.addAction(self._act_startup)

        self._menu.addSeparator()
        act_quit = QAction("Quit TermReader", self._menu)
        act_quit.triggered.connect(self.quit_clicked.emit)
        self._menu.addAction(act_quit)

    def show(self) -> None:
        self._tray.show()

    def hide(self) -> None:
        self._tray.hide()

    def notify(self, title: str, message: str) -> None:
        if self._tray.isVisible():
            self._tray.showMessage(title, message, QSystemTrayIcon.MessageIcon.Information, 2500)

    def sync_state(
        self, voice: str, speed: float, smart_prose: bool, start_with_win: bool
    ) -> None:
        if self._act_prose is not None:
            self._act_prose.setChecked(smart_prose)
        if self._act_startup is not None:
            self._act_startup.setChecked(start_with_win)
        for vid, act in self._voice_actions.items():
            act.setChecked(vid == voice)
        for sp, act in self._speed_actions.items():
            act.setChecked(abs(sp - speed) < 1e-4)

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.toggle_drawer_clicked.emit()
