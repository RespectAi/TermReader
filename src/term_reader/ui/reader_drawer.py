"""Docked Reader Drawer for long terminal outputs and Markdown artifacts with click-to-jump sync."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QFont,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from term_reader.text.cleaner import SpokenSentence
from term_reader.tts.models import WordTiming
from term_reader.uia.win32_utils import physical_rect_to_qt_logical

DRAWER_QSS = """
QWidget#ReaderDrawer {
    background-color: #0B1120;
    color: #E2E8F0;
    border: 1px solid #1E293B;
}
QLabel#DrawerTitle {
    color: #F8FAFC;
    font-family: "Segoe UI", sans-serif;
    font-size: 13px;
    font-weight: 700;
}
QLabel#DrawerSubtitle {
    color: #94A3B8;
    font-family: "Segoe UI", sans-serif;
    font-size: 11px;
}
QPushButton {
    background-color: #1E293B;
    color: #E2E8F0;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 4px 9px;
    font-family: "Segoe UI", sans-serif;
    font-size: 11.5px;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #334155;
    color: #FFFFFF;
}
QPushButton#PlayBtn {
    background-color: #0284C7;
    border-color: #38BDF8;
    color: #FFFFFF;
}
QPushButton#PlayBtn:hover {
    background-color: #0369A1;
}
QTextEdit#ReaderCanvas {
    background-color: #0F172A;
    color: #E2E8F0;
    border: 1px solid #1E293B;
    border-radius: 8px;
    padding: 12px;
    font-family: "Segoe UI", sans-serif;
    font-size: 14px;
    selection-background-color: #1D4ED8;
}
QProgressBar {
    background-color: #1E293B;
    border: none;
    border-radius: 2px;
    height: 4px;
}
QProgressBar::chunk {
    background-color: #38BDF8;
    border-radius: 2px;
}
"""


class _ClickableReaderEdit(QTextEdit):
    """Read-only QTextEdit emitting document character offset on single click."""

    clicked_position = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setReadOnly(True)
        self._press_pos = None

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        self._press_pos = event.pos()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        super().mouseReleaseEvent(event)
        if (
            self._press_pos is not None
            and (event.pos() - self._press_pos).manhattanLength() < 6
            and not self.textCursor().hasSelection()
        ):
            cur = self.cursorForPosition(event.pos())
            self.clicked_position.emit(cur.position())
        self._press_pos = None


class ReaderDrawer(QWidget):
    """Side-docked reader panel with dual sentence+word highlighting, click-to-jump, and .md drop."""

    play_pause_clicked = Signal()
    stop_clicked = Signal()
    prev_clicked = Signal()
    next_clicked = Signal()
    speed_cycle_clicked = Signal()
    smart_prose_toggled = Signal(bool)
    sentence_clicked = Signal(int)
    open_artifact_requested = Signal(str)
    reread_terminal_requested = Signal()

    def __init__(self, width: int = 430, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ReaderDrawer")
        self.setWindowTitle("TermReader — Reader Drawer")
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.CustomizeWindowHint
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self.setAcceptDrops(True)
        self.setStyleSheet(DRAWER_QSS)
        self.resize(width, 620)

        self._sentences: list[SpokenSentence] = []
        self._doc_ranges: list[tuple[int, int]] = []  # (start_pos, end_pos) per sentence
        self._smart_prose = True
        self._sentence_bg = QColor(56, 189, 248, 42)
        self._word_bg = QColor(250, 204, 21, 130)
        self._word_fg = QColor("#0F172A")

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 12)
        root.setSpacing(8)

        # Header row
        header = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(1)
        self._lbl_title = QLabel("Reader Drawer", self)
        self._lbl_title.setObjectName("DrawerTitle")
        self._lbl_subtitle = QLabel("Click any sentence to jump · Drop any .md artifact here", self)
        self._lbl_subtitle.setObjectName("DrawerSubtitle")
        title_col.addWidget(self._lbl_title)
        title_col.addWidget(self._lbl_subtitle)
        header.addLayout(title_col, 1)

        self._btn_open_md = QPushButton("Open .md", self)
        self._btn_open_md.setToolTip("Load a Markdown artifact file to read aloud")
        self._btn_open_md.clicked.connect(self._browse_artifact)
        header.addWidget(self._btn_open_md)

        self._btn_from_term = QPushButton("Terminal", self)
        self._btn_from_term.setToolTip("Capture latest output from Windows Terminal")
        self._btn_from_term.clicked.connect(self.reread_terminal_requested.emit)
        header.addWidget(self._btn_from_term)
        root.addLayout(header)

        # Playback controls row
        ctrl = QHBoxLayout()
        ctrl.setSpacing(5)
        self._btn_prev = QPushButton("⏮", self)
        self._btn_prev.clicked.connect(self.prev_clicked.emit)
        ctrl.addWidget(self._btn_prev)

        self._btn_play = QPushButton("▶ Play", self)
        self._btn_play.setObjectName("PlayBtn")
        self._btn_play.clicked.connect(self.play_pause_clicked.emit)
        ctrl.addWidget(self._btn_play)

        self._btn_next = QPushButton("⏭", self)
        self._btn_next.clicked.connect(self.next_clicked.emit)
        ctrl.addWidget(self._btn_next)

        self._btn_stop = QPushButton("■", self)
        self._btn_stop.clicked.connect(self.stop_clicked.emit)
        ctrl.addWidget(self._btn_stop)

        self._btn_speed = QPushButton("1.15×", self)
        self._btn_speed.clicked.connect(self.speed_cycle_clicked.emit)
        ctrl.addWidget(self._btn_speed)

        self._btn_mode = QPushButton("Prose", self)
        self._btn_mode.clicked.connect(self._on_mode_click)
        ctrl.addWidget(self._btn_mode)

        ctrl.addStretch(1)
        self._lbl_count = QLabel("0 / 0", self)
        self._lbl_count.setObjectName("DrawerSubtitle")
        ctrl.addWidget(self._lbl_count)
        root.addLayout(ctrl)

        self._progress = QProgressBar(self)
        self._progress.setTextVisible(False)
        self._progress.setRange(0, 1)
        self._progress.setValue(0)
        root.addWidget(self._progress)

        # Interactive text canvas
        self._editor = _ClickableReaderEdit(self)
        self._editor.setObjectName("ReaderCanvas")
        self._editor.clicked_position.connect(self._on_doc_clicked)
        root.addWidget(self._editor, 1)

    def dock_beside_window_physical(self, wt_rect_phys: tuple[int, int, int, int]) -> None:
        """Position the drawer cleanly beside Windows Terminal (right side, or left if tight)."""
        wt_log = physical_rect_to_qt_logical(*wt_rect_phys)
        screen = self.screen()
        avail = screen.availableGeometry() if screen else wt_log.toRect()
        w = max(360, min(self.width(), 540))
        h = max(420, min(int(wt_log.height()), avail.height() - 24))
        y = max(avail.top() + 8, min(int(wt_log.top()), avail.bottom() - h - 8))

        if wt_log.right() + w + 12 <= avail.right():
            x = int(wt_log.right() + 8)
        elif wt_log.left() - w - 12 >= avail.left():
            x = int(wt_log.left() - w - 8)
        else:
            x = avail.right() - w - 12
        self.setGeometry(x, y, w, h)

    def set_content(self, title: str, subtitle: str, sentences: list[SpokenSentence]) -> None:
        self._lbl_title.setText(title)
        self._lbl_subtitle.setText(subtitle)
        self._sentences = list(sentences)
        self._rebuild_document()

    def append_sentences(self, new_sentences: list[SpokenSentence]) -> None:
        if not new_sentences:
            return
        self._sentences.extend(new_sentences)
        cur = self._editor.textCursor()
        cur.movePosition(QTextCursor.MoveOperation.End)
        for sent in new_sentences:
            self._insert_sentence(cur, sent)
        self._progress.setMaximum(max(1, len(self._sentences)))

    def _rebuild_document(self) -> None:
        self._editor.clear()
        self._editor.setExtraSelections([])
        self._doc_ranges = []
        cur = self._editor.textCursor()
        for sent in self._sentences:
            self._insert_sentence(cur, sent)
        self._progress.setMaximum(max(1, len(self._sentences)))
        self._progress.setValue(0)
        self._lbl_count.setText(f"0 / {len(self._sentences)}")

    def _insert_sentence(self, cur: QTextCursor, sent: SpokenSentence) -> None:
        if self._doc_ranges:
            # Blank paragraph gap before headings or code summaries; compact gap between sentences
            sep = "\n\n" if (sent.is_heading or sent.is_code_summary) else "  "
            cur.insertText(sep, QTextCharFormat())

        start_pos = cur.position()
        fmt = QTextCharFormat()
        if sent.is_heading:
            fmt.setFontWeight(QFont.Weight.Bold)
            fmt.setFontPointSize(13.5)
            fmt.setForeground(QColor("#7DD3FC"))
        elif sent.is_code_summary:
            fmt.setFontItalic(True)
            fmt.setForeground(QColor("#94A3B8"))
            fmt.setBackground(QColor(30, 41, 59, 170))
        else:
            fmt.setForeground(QColor("#E2E8F0"))

        cur.insertText(sent.spoken_text, fmt)
        end_pos = cur.position()
        self._doc_ranges.append((start_pos, end_pos))

        if sent.is_heading or sent.is_code_summary:
            cur.insertText("\n", QTextCharFormat())

    def sync_controls(self, state: str, speed: float, smart_prose: bool, idx: int, total: int) -> None:
        self._smart_prose = smart_prose
        self._btn_speed.setText(f"{speed:g}×")
        self._btn_mode.setText("Prose" if smart_prose else "All")
        if state == "playing":
            self._btn_play.setText("⏸ Pause")
        elif state == "paused":
            self._btn_play.setText("▶ Resume")
        elif state == "loading":
            self._btn_play.setText("Loading…")
        else:
            self._btn_play.setText("▶ Play")
        self._progress.setMaximum(max(1, total))
        self._progress.setValue(min(idx + 1, total) if total and state != "idle" else 0)
        self._lbl_count.setText(f"{(idx + 1) if total and state != 'idle' else 0} / {total}")

    def highlight_progress(self, sentence_idx: int, word: WordTiming | None) -> None:
        if sentence_idx < 0 or sentence_idx >= len(self._doc_ranges):
            self._editor.setExtraSelections([])
            return

        s_start, s_end = self._doc_ranges[sentence_idx]
        selections: list[QTextEdit.ExtraSelection] = []

        # Sentence band
        sel_sent = QTextEdit.ExtraSelection()
        c_sent = self._editor.textCursor()
        c_sent.setPosition(s_start)
        c_sent.setPosition(s_end, QTextCursor.MoveMode.KeepAnchor)
        sel_sent.cursor = c_sent
        f_sent = QTextCharFormat()
        f_sent.setBackground(self._sentence_bg)
        sel_sent.format = f_sent
        selections.append(sel_sent)

        # Active word highlight
        scroll_pos = s_start
        if word is not None:
            w0 = min(s_end, s_start + word.spoken_char_start)
            w1 = min(s_end, s_start + word.spoken_char_end)
            if w1 > w0:
                sel_word = QTextEdit.ExtraSelection()
                c_word = self._editor.textCursor()
                c_word.setPosition(w0)
                c_word.setPosition(w1, QTextCursor.MoveMode.KeepAnchor)
                sel_word.cursor = c_word
                f_word = QTextCharFormat()
                f_word.setBackground(self._word_bg)
                f_word.setForeground(self._word_fg)
                sel_word.format = f_word
                selections.append(sel_word)
                scroll_pos = w0

        self._editor.setExtraSelections(selections)

        # Smoothly keep active word visible inside drawer
        vis_cur = self._editor.textCursor()
        vis_cur.setPosition(scroll_pos)
        self._editor.setTextCursor(vis_cur)
        self._editor.ensureCursorVisible()

    def clear_highlight(self) -> None:
        self._editor.setExtraSelections([])

    def _on_doc_clicked(self, pos: int) -> None:
        for idx, (s, e) in enumerate(self._doc_ranges):
            if s <= pos <= e:
                self.sentence_clicked.emit(idx)
                return

    def _on_mode_click(self) -> None:
        self._smart_prose = not self._smart_prose
        self._btn_mode.setText("Prose" if self._smart_prose else "All")
        self.smart_prose_toggled.emit(self._smart_prose)

    def _browse_artifact(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Open Markdown Artifact",
            str(Path.home()),
            "Markdown & Text Files (*.md *.markdown *.txt);;All Files (*.*)",
        )
        if path:
            self.open_artifact_requested.emit(path)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # type: ignore[override]
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile() and url.toLocalFile().lower().endswith(
                    (".md", ".markdown", ".txt")
                ):
                    event.acceptProposedAction()
                    return
        event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:  # type: ignore[override]
        for url in event.mimeData().urls():
            if url.isLocalFile():
                path = url.toLocalFile()
                if path.lower().endswith((".md", ".markdown", ".txt")):
                    self.open_artifact_requested.emit(path)
                    event.acceptProposedAction()
                    return
        event.ignore()
