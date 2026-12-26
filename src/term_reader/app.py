"""Main TermReader coordinator wiring UIA, text pipeline, TTS playback, overlays, drawer, and tray."""

from __future__ import annotations

import logging
import os
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Literal

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication, QFileDialog

from term_reader.config import (
    AppConfig,
    is_start_with_windows_enabled,
    set_start_with_windows,
)
from term_reader.text.block_detector import DetectedBlock, detect_block
from term_reader.text.cleaner import (
    RowHighlightSpan,
    SpokenSentence,
    clean_grid_lines,
    clean_markdown_text,
)
from term_reader.text.live_tailer import LiveTailState
from term_reader.tts.models import WordTiming
from term_reader.tts.pipeline import TTSPipeline
from term_reader.uia.terminal_bridge import PaneGeometry, TerminalBridge, TerminalSnapshot
from term_reader.uia.win32_utils import (
    GlobalHotkeyManager,
    find_topmost_windows_terminal,
    get_foreground_hwnd,
    get_window_rect_physical,
    is_hwnd_belonging_to_pid,
    is_microphone_in_use,
    is_window_alive,
    is_window_usable,
    is_windows_terminal_hwnd,
)
from term_reader.ui.floating_pill import FloatingPill
from term_reader.ui.highlight_overlay import HighlightOverlay
from term_reader.ui.reader_drawer import ReaderDrawer
from term_reader.ui.tray import TrayController

logger = logging.getLogger(__name__)


class TermReaderApp(QObject):
    """Coordinates Windows Terminal tracking, live reading, auto-scroll, and Reader Drawer."""

    _geometry_ready = Signal(object)       # PaneGeometry | None
    _capture_ready = Signal(object, bool)  # (TerminalSnapshot | None, open_drawer_only)
    _tail_snapshot_ready = Signal(object)  # TerminalSnapshot | None
    _scroll_done = Signal(int)             # actual confirmed scroll_val

    def __init__(self, app: QApplication) -> None:
        super().__init__()
        self._app = app
        self._our_pid = os.getpid()
        self._config = AppConfig.load()

        self._bridge = TerminalBridge()
        self._bridge.start()

        self._tts = TTSPipeline(self)
        self._tts.configure(self._config.voice, self._config.speed, self._config.volume)
        self._tts.set_playback_guard(self._can_start_audio_now)
        self._tts.trigger_startup_warmup()

        self._overlay = HighlightOverlay()
        self._overlay.set_color_preset(self._config.highlight_colors())

        self._pill = FloatingPill()
        self._drawer = ReaderDrawer(width=self._config.drawer_width)
        self._tray = TrayController(self)
        self._hotkeys = GlobalHotkeyManager(self)

        # Tracking state
        self._tracked_wt_hwnd: int | None = None
        self._last_geom: PaneGeometry | None = None
        self._geom_future: Future | None = None
        self._tail_future: Future | None = None

        # Active reading session state
        self._session_source: Literal["none", "terminal", "artifact"] = "none"
        self._session_hwnd: int | None = None
        self._session_tab_rid: tuple[int, ...] | None = None
        self._session_tab_missing_polls: int = 0
        self._on_session_tab: bool = True
        self._session_snapshot: TerminalSnapshot | None = None
        self._session_block: DetectedBlock | None = None
        self._artifact_path: str | None = None
        self._artifact_markdown: str = ""
        self._sentences: list[SpokenSentence] = []
        self._tailer: LiveTailState | None = None

        self._live_scroll_val: int = 0
        self._live_row_rects: list[tuple[float, float, float, float]] = []
        self._expected_scroll_val: int = 0
        self._last_autoscroll_at: float = 0.0
        self._scroll_in_flight: bool = False
        self._scroll_settled_at: float = 0.0
        self._tab_poll_counter: int = 0
        self._manual_scroll_override: bool = False
        self._row_drift_offset: int = 0
        self._active_sentence_idx: int = -1
        self._active_word: WordTiming | None = None

        self._wire_signals()
        self._sync_all_ui_config()

        # Timers
        self._focus_timer = QTimer(self)
        self._focus_timer.setInterval(150)
        self._focus_timer.timeout.connect(self._poll_window_focus)
        self._focus_timer.start()

        self._tail_timer = QTimer(self)
        self._tail_timer.setInterval(650)
        self._tail_timer.timeout.connect(self._poll_live_tail)

        # Active microphone / voice-dictation safeguard (checks Windows ConsentStore every 250 ms)
        self._mic_paused = False
        self._mic_timer = QTimer(self)
        self._mic_timer.setInterval(250)
        self._mic_timer.timeout.connect(self._poll_microphone_guard)
        self._mic_timer.start()

        # Start hotkeys & tray
        registered = self._hotkeys.start()
        logger.info("Registered global hotkeys: %s", registered)
        self._tray.show()

    def _wire_signals(self) -> None:
        self._geometry_ready.connect(self._on_geometry_ready)
        self._capture_ready.connect(self._on_capture_ready)
        self._tail_snapshot_ready.connect(self._on_tail_snapshot_ready)
        self._scroll_done.connect(self._on_scroll_done)

        # Hotkeys
        self._hotkeys.triggered.connect(self._on_hotkey)

        # Floating Pill
        self._pill.read_or_toggle_clicked.connect(self.read_or_toggle)
        self._pill.stop_clicked.connect(self.stop_reading)
        self._pill.prev_clicked.connect(self._tts.prev_sentence)
        self._pill.next_clicked.connect(self._tts.next_sentence)
        self._pill.speed_cycle_clicked.connect(self.cycle_speed)
        self._pill.smart_prose_toggled.connect(self.set_smart_prose)
        self._pill.drawer_toggled.connect(self.toggle_drawer)
        self._pill.refollow_clicked.connect(self._refollow_auto_scroll)
        self._pill.retry_online_clicked.connect(self._tts.retry_online_now)
        self._pill.artifact_clicked.connect(self.open_artifact_file)
        self._pill.voice_selected.connect(self.set_voice)
        self._pill.preset_selected.connect(self.set_highlight_preset)
        self._pill.auto_scroll_toggled.connect(self.set_auto_scroll)
        self._pill.live_append_toggled.connect(self.set_live_append)
        self._pill.skip_thoughts_toggled.connect(self.set_skip_thoughts)
        self._pill.pause_on_mic_toggled.connect(self.set_pause_on_mic)
        self._pill.start_with_windows_toggled.connect(self.set_start_with_windows)

        # Reader Drawer
        self._drawer.play_pause_clicked.connect(self.read_or_toggle)
        self._drawer.stop_clicked.connect(self.stop_reading)
        self._drawer.prev_clicked.connect(self._tts.prev_sentence)
        self._drawer.next_clicked.connect(self._tts.next_sentence)
        self._drawer.speed_cycle_clicked.connect(self.cycle_speed)
        self._drawer.smart_prose_toggled.connect(self.set_smart_prose)
        self._drawer.sentence_clicked.connect(self._on_drawer_sentence_clicked)
        self._drawer.open_artifact_requested.connect(self.open_artifact_file)
        self._drawer.reread_terminal_requested.connect(self._capture_and_read_terminal)

        # System Tray
        self._tray.read_clicked.connect(self.read_or_toggle)
        self._tray.stop_clicked.connect(self.stop_reading)
        self._tray.toggle_drawer_clicked.connect(self.toggle_drawer)
        self._tray.open_artifact_clicked.connect(self._browse_and_open_artifact)
        self._tray.smart_prose_toggled.connect(self.set_smart_prose)
        self._tray.voice_selected.connect(self.set_voice)
        self._tray.speed_selected.connect(self.set_speed)
        self._tray.start_with_windows_toggled.connect(self.set_start_with_windows)
        self._tray.quit_clicked.connect(self.shutdown)

        # TTS Pipeline
        self._tts.state_changed.connect(self._on_tts_state_changed)
        self._tts.sentence_started.connect(self._on_sentence_started)
        self._tts.word_tick.connect(self._on_word_tick)
        self._tts.engine_changed.connect(self._on_engine_changed)
        self._tts.error_occurred.connect(lambda msg: logger.warning("TTS: %s", msg))

    def _sync_all_ui_config(self) -> None:
        startup_on = is_start_with_windows_enabled()
        self._pill.sync_config(
            voice=self._config.voice,
            speed=self._config.speed,
            smart_prose=self._config.smart_prose,
            preset=self._config.highlight_preset,
            auto_scroll=self._config.auto_scroll,
            live_append=self._config.live_append,
            start_with_win=startup_on,
            skip_thoughts=self._config.skip_thoughts,
            pause_on_mic=self._config.pause_on_mic,
        )
        self._tray.sync_state(
            voice=self._config.voice,
            speed=self._config.speed,
            smart_prose=self._config.smart_prose,
            start_with_win=startup_on,
        )
        self._drawer.sync_controls(
            state=self._tts.state,
            speed=self._config.speed,
            smart_prose=self._config.smart_prose,
            idx=max(0, self._active_sentence_idx),
            total=len(self._sentences),
        )

    # ---- Hotkey & Action Handlers ----

    def _on_hotkey(self, name: str) -> None:
        if name == "play_pause":
            self.read_or_toggle()
        elif name == "stop":
            self.stop_reading()
        elif name == "toggle_drawer":
            self.toggle_drawer()

    def _can_start_audio_now(self) -> bool:
        if self._config.pause_on_mic and is_microphone_in_use():
            self._mic_paused = True
            self._pill.set_mic_paused_badge(True)
            return False
        return True

    def _poll_microphone_guard(self) -> None:
        if not self._config.pause_on_mic:
            return
        if self._tts.state in ("playing", "loading"):
            if is_microphone_in_use():
                logger.info("Active microphone detected — auto-pausing TermReader to protect dictation.")
                self._mic_paused = True
                self._tts.pause()
                self._pill.set_mic_paused_badge(True)

    def read_or_toggle(self) -> None:
        if self._tts.state in ("playing", "paused"):
            if self._tts.state == "paused":
                self._mic_paused = False
                self._pill.set_mic_paused_badge(False)
            self._tts.toggle_pause()
            return
        if self._tts.state == "loading":
            # Clicking while stuck loading cancels and restarts cleanly instead of being dead!
            self.stop_reading()
            return

        # If Reader Drawer is focused with a loaded artifact, replay the artifact
        if (
            self._drawer.isVisible()
            and self._drawer.isActiveWindow()
            and self._session_source == "artifact"
            and self._sentences
        ):
            self._tts.start_sentences(self._sentences, start_index=0)
            return

        self._capture_and_read_terminal()

    def stop_reading(self) -> None:
        self._tail_timer.stop()
        self._tailer = None
        self._tts.stop()
        self._session_hwnd = None
        self._session_tab_rid = None
        self._session_tab_missing_polls = 0
        self._on_session_tab = True
        self._active_sentence_idx = -1
        self._active_word = None
        self._scroll_in_flight = False
        self._manual_scroll_override = False
        self._mic_paused = False
        self._row_drift_offset = 0
        self._overlay.clear_highlights()
        self._drawer.clear_highlight()
        self._pill.set_manual_scroll_paused(False)
        self._pill.set_offline_badge(False)
        self._pill.set_mic_paused_badge(False)
        self._pill.set_playback_state("idle", 0, 0)
        self._drawer.sync_controls(
            "idle", self._config.speed, self._config.smart_prose, 0, len(self._sentences)
        )

    def toggle_drawer(self) -> None:
        if self._drawer.isVisible():
            self._drawer.hide()
            return

        wt = self._resolve_terminal_hwnd()
        if wt:
            rect = get_window_rect_physical(wt)
            if rect:
                self._drawer.dock_beside_window_physical(rect)

        self._drawer.show()
        self._drawer.raise_()

        # If drawer is empty and a Windows Terminal is open, pre-populate from terminal without auto-playing
        if not self._sentences and wt:
            self._request_terminal_capture(wt, open_drawer_only=True)

    def _browse_and_open_artifact(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self._drawer if self._drawer.isVisible() else None,
            "Open Markdown Artifact",
            str(Path.home()),
            "Markdown & Text Files (*.md *.markdown *.txt);;All Files (*.*)",
        )
        if path:
            self.open_artifact_file(path)

    def open_artifact_file(self, path: str) -> None:
        p = Path(path)
        if not p.is_file():
            self._tray.notify("TermReader", f"File not found: {p.name}")
            return
        try:
            content = p.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            self._tray.notify("TermReader", f"Could not read {p.name}: {exc}")
            return

        self._tail_timer.stop()
        self._tailer = None
        self._overlay.clear_highlights()

        self._session_source = "artifact"
        self._session_snapshot = None
        self._session_block = None
        self._artifact_path = str(p)
        self._artifact_markdown = content
        self._config.add_recent_artifact(str(p))
        self._config.save()

        sentences = clean_markdown_text(
            content,
            smart_prose=self._config.smart_prose,
            code_block_min_lines=self._config.code_block_min_lines,
        )
        self._sentences = sentences
        self._drawer.set_content(
            title=f"Artifact · {p.name}",
            subtitle=f"{len(sentences)} sentences · Click any sentence to jump",
            sentences=sentences,
        )

        wt = self._resolve_terminal_hwnd()
        if wt and not self._drawer.isVisible():
            rect = get_window_rect_physical(wt)
            if rect:
                self._drawer.dock_beside_window_physical(rect)
        self._drawer.show()
        self._drawer.raise_()

        if sentences:
            self._tts.start_sentences(sentences, start_index=0)
        else:
            self._tray.notify("TermReader", f"No readable text found in {p.name}.")

    # ---- Settings Mutators ----

    def cycle_speed(self) -> None:
        self._config.next_speed()
        self._config.save()
        self._tts.configure(self._config.voice, self._config.speed, self._config.volume)
        self._sync_all_ui_config()

    def set_speed(self, speed: float) -> None:
        self._config.speed = float(speed)
        self._config.save()
        self._tts.configure(self._config.voice, self._config.speed, self._config.volume)
        self._sync_all_ui_config()

    def set_voice(self, voice: str) -> None:
        self._config.voice = voice
        self._config.save()
        self._tts.configure(self._config.voice, self._config.speed, self._config.volume)
        self._sync_all_ui_config()

    def set_highlight_preset(self, preset: str) -> None:
        self._config.highlight_preset = preset
        self._config.save()
        self._overlay.set_color_preset(self._config.highlight_colors())
        self._sync_all_ui_config()

    def set_auto_scroll(self, enabled: bool) -> None:
        self._config.auto_scroll = bool(enabled)
        self._config.save()
        if enabled:
            self._manual_scroll_override = False
            self._pill.set_manual_scroll_paused(False)
        self._sync_all_ui_config()

    def set_live_append(self, enabled: bool) -> None:
        self._config.live_append = bool(enabled)
        self._config.save()
        if not enabled:
            self._tail_timer.stop()
        elif self._session_source == "terminal" and self._tts.state in ("playing", "paused"):
            self._tail_timer.start()
        self._sync_all_ui_config()

    def set_skip_thoughts(self, enabled: bool) -> None:
        if self._config.skip_thoughts == bool(enabled):
            return
        self._config.skip_thoughts = bool(enabled)
        self._config.save()
        self._sync_all_ui_config()
        if self._session_source == "terminal" and self._session_block is not None:
            self._reclean_active_session()

    def set_pause_on_mic(self, enabled: bool) -> None:
        self._config.pause_on_mic = bool(enabled)
        self._config.save()
        if not enabled:
            self._mic_paused = False
            self._pill.set_mic_paused_badge(False)
        self._sync_all_ui_config()

    def set_start_with_windows(self, enabled: bool) -> None:
        set_start_with_windows(bool(enabled))
        self._sync_all_ui_config()

    def set_smart_prose(self, enabled: bool) -> None:
        if self._config.smart_prose == bool(enabled):
            return
        self._config.smart_prose = bool(enabled)
        self._config.save()
        self._sync_all_ui_config()
        self._reclean_active_session()

    def _reclean_active_session(self) -> None:
        # Re-clean current session cleanly around current row if active
        if not self._sentences:
            return
        cur_row = (
            self._sentences[self._active_sentence_idx].source_row_start
            if 0 <= self._active_sentence_idx < len(self._sentences)
            else 0
        )
        was_playing = self._tts.state in ("playing", "loading")

        if self._session_source == "terminal" and self._session_block is not None:
            thought_rows = (
                self._session_snapshot.thought_rows
                if self._session_snapshot is not None
                else frozenset()
            )
            new_sents = clean_grid_lines(
                self._session_block.lines,
                smart_prose=self._config.smart_prose,
                code_block_min_lines=self._config.code_block_min_lines,
                skip_thoughts=self._config.skip_thoughts,
                thought_rows=thought_rows,
            )
            title = f"Terminal · {self._session_block.label}"
        elif self._session_source == "artifact" and self._artifact_markdown:
            new_sents = clean_markdown_text(
                self._artifact_markdown,
                smart_prose=self._config.smart_prose,
                code_block_min_lines=self._config.code_block_min_lines,
            )
            title = f"Artifact · {Path(self._artifact_path or '').name}"
        else:
            return

        if not new_sents:
            return

        resume_idx = 0
        for idx, s in enumerate(new_sents):
            if s.source_row_start >= cur_row:
                resume_idx = idx
                break
        else:
            resume_idx = len(new_sents) - 1

        self._sentences = new_sents
        self._drawer.set_content(
            title=title,
            subtitle=f"{len(new_sents)} sentences · {'Smart Prose' if self._config.smart_prose else 'Read All'}",
            sentences=new_sents,
        )
        if was_playing:
            self._tts.start_sentences(new_sents, start_index=resume_idx)

    # ---- Windows Terminal Tracking & Capture ----

    def _resolve_terminal_hwnd(self) -> int | None:
        if self._tracked_wt_hwnd and is_windows_terminal_hwnd(self._tracked_wt_hwnd):
            return self._tracked_wt_hwnd
        return find_topmost_windows_terminal()

    def _poll_window_focus(self) -> None:
        # 1. Immediately stop reading if the source Windows Terminal window was closed
        session_active = (
            self._session_source == "terminal"
            and self._session_hwnd is not None
            and self._tts.state in ("playing", "paused", "loading")
        )
        if session_active and not is_window_alive(self._session_hwnd or 0):
            logger.info("Source Windows Terminal window closed — stopping TermReader.")
            self.stop_reading()
            return

        # Only scan TabItems periodically (~600 ms = every 4th tick) while a terminal session
        # is actively reading, keeping normal geometry/scroll polling fast and unclogged.
        self._tab_poll_counter = (self._tab_poll_counter + 1) % 4
        want_tabs = session_active and (self._tab_poll_counter == 0)

        fg = get_foreground_hwnd()
        fg_is_wt = is_windows_terminal_hwnd(fg)
        fg_is_ours = is_hwnd_belonging_to_pid(fg, self._our_pid)

        if fg_is_wt:
            self._tracked_wt_hwnd = fg
        elif not fg_is_ours:
            # Another unrelated app took focus — hide floating terminal widgets cleanly
            if self._pill.isVisible():
                self._pill.hide()
            if self._overlay.isVisible():
                self._overlay.hide()
            # Still poll the active session WT window's tabs periodically so closing a tab stops playback
            if want_tabs and self._session_hwnd is not None:
                if self._geom_future is None or self._geom_future.done():
                    fut = self._bridge.capture_geometry_async(self._session_hwnd, include_tabs=True)
                    self._geom_future = fut
                    fut.add_done_callback(self._dispatch_geometry_future)
            return

        target_wt = self._tracked_wt_hwnd
        if not target_wt or not is_window_usable(target_wt):
            if self._pill.isVisible():
                self._pill.hide()
            if self._overlay.isVisible():
                self._overlay.hide()
            if want_tabs and self._session_hwnd is not None:
                if self._geom_future is None or self._geom_future.done():
                    fut = self._bridge.capture_geometry_async(self._session_hwnd, include_tabs=True)
                    self._geom_future = fut
                    fut.add_done_callback(self._dispatch_geometry_future)
            return

        # Avoid stacking overlapping UIA geometry requests
        if self._geom_future is not None and not self._geom_future.done():
            return
        fut = self._bridge.capture_geometry_async(
            target_wt, include_tabs=(want_tabs and target_wt == self._session_hwnd)
        )
        self._geom_future = fut
        fut.add_done_callback(self._dispatch_geometry_future)

    def _dispatch_geometry_future(self, fut: Future) -> None:
        try:
            geom = fut.result()
        except Exception:
            geom = None
        self._geometry_ready.emit(geom)

    def _check_session_tab_lifecycle(self, geom: PaneGeometry) -> bool:
        """Check whether the reading session's WT tab is still open and currently active.

        Returns True if the session should remain active, False if stopped due to tab close.
        """
        if (
            self._session_source != "terminal"
            or self._session_hwnd != geom.hwnd
            or self._tts.state not in ("playing", "paused", "loading")
        ):
            return True

        # Detect closed tab by checking RuntimeId membership across all open TabItems
        if self._session_tab_rid is not None and geom.open_tab_rids:
            if self._session_tab_rid not in geom.open_tab_rids:
                self._session_tab_missing_polls += 1
                if self._session_tab_missing_polls >= 2:
                    logger.info("Source terminal tab closed — stopping TermReader.")
                    self.stop_reading()
                    return False
                return True
            self._session_tab_missing_polls = 0

        # Track whether user is currently viewing the session's tab vs another tab
        if self._session_tab_rid is not None and geom.active_tab_rid is not None:
            on_tab = geom.active_tab_rid == self._session_tab_rid
            if on_tab != self._on_session_tab:
                self._on_session_tab = on_tab
                if not on_tab:
                    self._overlay.clear_highlights()
                else:
                    self._render_current_terminal_highlight()
        return True

    def _on_geometry_ready(self, geom: PaneGeometry | None) -> None:
        if geom is None:
            # If the session window disappeared mid-poll, stop reading immediately
            if (
                self._session_source == "terminal"
                and self._session_hwnd is not None
                and self._tts.state in ("playing", "paused", "loading")
                and not is_window_alive(self._session_hwnd)
            ):
                logger.info("Source Windows Terminal window gone — stopping TermReader.")
                self.stop_reading()
            return

        if not self._check_session_tab_lifecycle(geom):
            return

        fg = get_foreground_hwnd()
        if not (is_windows_terminal_hwnd(fg) or is_hwnd_belonging_to_pid(fg, self._our_pid)):
            return
        if not is_window_usable(geom.hwnd):
            self._pill.hide()
            self._overlay.hide()
            return
        if self._tracked_wt_hwnd and geom.hwnd != self._tracked_wt_hwnd:
            return

        self._last_geom = geom
        self._pill.anchor_to_pane_physical(geom.pane_rect)
        if not self._pill.isVisible():
            self._pill.show()

        self._overlay.set_pane_rect_physical(geom.pane_rect)

        # Keep live scroll & row rects synchronized ONLY while viewing the session's own tab
        # and NEVER let a stale pre-scroll geometry response overwrite a newer auto-scroll!
        if (
            self._session_source == "terminal"
            and self._session_hwnd == geom.hwnd
            and self._on_session_tab
            and self._tts.state in ("playing", "paused", "loading")
        ):
            if geom.row_rects:
                self._live_row_rects = geom.row_rects
            is_stale_scroll = (
                self._scroll_in_flight or geom.timestamp < self._scroll_settled_at
            )
            if not is_stale_scroll and geom.scroll_val != self._live_scroll_val:
                within_grace = (time.monotonic() - self._last_autoscroll_at) < 0.65
                if not within_grace and geom.scroll_val != self._expected_scroll_val:
                    self._manual_scroll_override = True
                    self._pill.set_manual_scroll_paused(True)
                self._live_scroll_val = geom.scroll_val
                self._render_current_terminal_highlight()

    def _capture_and_read_terminal(self) -> None:
        wt = self._resolve_terminal_hwnd()
        if not wt:
            self._tray.notify("TermReader", "No active Windows Terminal window found.")
            return
        self._tracked_wt_hwnd = wt
        self._pill.set_playback_state("loading", 0, 0)
        self._request_terminal_capture(wt, open_drawer_only=False)

    def _request_terminal_capture(self, hwnd: int, open_drawer_only: bool) -> None:
        fut = self._bridge.capture_snapshot_async(hwnd)

        def _done(f: Future) -> None:
            try:
                snap = f.result()
            except Exception:
                snap = None
            self._capture_ready.emit(snap, open_drawer_only)

        fut.add_done_callback(_done)

    def _on_capture_ready(self, snapshot: TerminalSnapshot | None, open_drawer_only: bool) -> None:
        if snapshot is None:
            self._pill.set_playback_state("idle", 0, 0)
            self._tray.notify("TermReader", "Could not read text from Windows Terminal.")
            return

        block = detect_block(snapshot, mode="auto")
        if block is None or not block.lines:
            self._pill.set_playback_state("idle", 0, 0)
            self._tray.notify("TermReader", "No readable text found in the active terminal pane.")
            return

        sentences = clean_grid_lines(
            block.lines,
            smart_prose=self._config.smart_prose,
            code_block_min_lines=self._config.code_block_min_lines,
            skip_thoughts=self._config.skip_thoughts,
            thought_rows=snapshot.thought_rows,
        )
        if not sentences:
            self._pill.set_playback_state("idle", 0, 0)
            self._tray.notify("TermReader", "Detected block contained no speakable text.")
            return

        self._session_source = "terminal"
        self._session_hwnd = snapshot.hwnd
        self._session_tab_rid = snapshot.active_tab_rid
        self._session_tab_missing_polls = 0
        self._on_session_tab = True
        self._session_snapshot = snapshot
        self._session_block = block
        self._sentences = sentences
        self._live_scroll_val = snapshot.scroll_val
        self._expected_scroll_val = snapshot.scroll_val
        self._live_row_rects = snapshot.row_rects
        self._manual_scroll_override = False
        self._row_drift_offset = 0
        self._active_sentence_idx = 0
        self._active_word = None

        self._overlay.set_pane_rect_physical(snapshot.pane_rect)
        self._pill.set_manual_scroll_paused(False)
        self._pill.set_detected_artifact(block.artifact_paths[0] if block.artifact_paths else None)
        self._drawer.set_content(
            title=f"Terminal · {block.label}",
            subtitle=f"{len(sentences)} sentences · Click any sentence to jump",
            sentences=sentences,
        )

        if open_drawer_only:
            self._pill.set_playback_state("idle", 0, len(sentences))
            return

        # Enable live-append tailing only for normal scrolling buffers (NOT alternate-screen TUIs like Codex)
        if self._config.live_append and block.source != "selection" and not snapshot.is_alternate_buffer:
            self._tailer = LiveTailState(committed_end_row=block.end_row)
            self._tail_timer.start()
        else:
            self._tailer = None
            self._tail_timer.stop()

        # Scroll smoothly to the beginning of the response if off-screen
        self._ensure_row_visible(sentences[0].source_row_start, force=True)
        self._tts.start_sentences(sentences, start_index=0)

    # ---- Live-Append Streaming Tail & TUI Redraw Re-Anchoring ----

    def _poll_live_tail(self) -> None:
        if (
            self._session_source != "terminal"
            or self._session_hwnd is None
            or not self._on_session_tab
            or self._tailer is None
            or self._tts.state not in ("playing", "paused", "loading")
        ):
            return
        if self._tail_future is not None and not self._tail_future.done():
            return
        fut = self._bridge.capture_snapshot_async(self._session_hwnd)
        self._tail_future = fut

        def _done(f: Future) -> None:
            try:
                snap = f.result()
            except Exception:
                snap = None
            self._tail_snapshot_ready.emit(snap)

        fut.add_done_callback(_done)

    def _on_tail_snapshot_ready(self, fresh: TerminalSnapshot | None) -> None:
        if (
            fresh is None
            or self._session_source != "terminal"
            or self._tailer is None
            or not self._on_session_tab
        ):
            return
        # Double-check tab wasn't switched/closed between request and response
        if (
            self._session_tab_rid is not None
            and fresh.active_tab_rid is not None
            and fresh.active_tab_rid != self._session_tab_rid
        ):
            return

        # Re-anchor ONLY if the exact line at `sent.source_row_start` shifted upward (ring-buffer cap)
        if 0 <= self._active_sentence_idx < len(self._sentences):
            sent = self._sentences[self._active_sentence_idx]
            needle = sent.anchor_row_text.strip()[:32]
            if len(needle) >= 8:
                expected_r = sent.source_row_start + self._row_drift_offset
                if not (
                    0 <= expected_r < len(fresh.lines) and needle in fresh.lines[expected_r]
                ):
                    for delta in (-1, -2, -3, -4, -5):
                        cand = sent.source_row_start + delta
                        if 0 <= cand < len(fresh.lines) and needle in fresh.lines[cand]:
                            self._row_drift_offset = delta
                            break

        # Update live buffer, row rects, and actual scroll position
        if self._session_snapshot is not None:
            self._session_snapshot = fresh
            self._live_row_rects = fresh.row_rects or self._live_row_rects

        delta_lines = self._tailer.poll_delta(fresh)
        if not delta_lines:
            return

        new_sents = clean_grid_lines(
            delta_lines,
            smart_prose=self._config.smart_prose,
            code_block_min_lines=self._config.code_block_min_lines,
            start_index=len(self._sentences),
            skip_thoughts=self._config.skip_thoughts,
            thought_rows=fresh.thought_rows,
        )
        if new_sents:
            self._sentences.extend(new_sents)
            self._drawer.append_sentences(new_sents)
            self._tts.append_sentences(new_sents)
            self._pill.set_playback_state(
                self._tts.state, max(0, self._active_sentence_idx), len(self._sentences)
            )

    # ---- Playback Sync, Dual Highlighting & Auto-Scroll ----

    def _on_tts_state_changed(self, state: str) -> None:
        self._pill.set_playback_state(
            state, max(0, self._active_sentence_idx), len(self._sentences)
        )
        self._drawer.sync_controls(
            state=state,
            speed=self._config.speed,
            smart_prose=self._config.smart_prose,
            idx=max(0, self._active_sentence_idx),
            total=len(self._sentences),
        )
        if state in ("idle", "finished"):
            self._tail_timer.stop()
            self._overlay.clear_highlights()
            self._drawer.clear_highlight()
            self._pill.set_manual_scroll_paused(False)
            self._pill.set_offline_badge(False)

    def _on_engine_changed(self, engine: str) -> None:
        self._pill.set_offline_badge(engine == "sapi")

    def _on_sentence_started(self, sentence_idx: int, engine: str) -> None:
        self._active_sentence_idx = sentence_idx
        self._active_word = None
        self._pill.set_offline_badge(engine == "sapi")
        self._pill.set_playback_state(self._tts.state, sentence_idx, len(self._sentences))
        self._drawer.sync_controls(
            self._tts.state, self._config.speed, self._config.smart_prose, sentence_idx, len(self._sentences)
        )
        self._drawer.highlight_progress(sentence_idx, None)

        if self._session_source == "terminal" and 0 <= sentence_idx < len(self._sentences):
            row = self._sentences[sentence_idx].source_row_start + self._row_drift_offset
            self._ensure_row_visible(row)
            self._render_current_terminal_highlight()

    def _on_word_tick(self, sentence_idx: int, word: WordTiming) -> None:
        self._active_sentence_idx = sentence_idx
        self._active_word = word
        self._drawer.highlight_progress(sentence_idx, word)

        if self._session_source == "terminal" and 0 <= sentence_idx < len(self._sentences):
            sent = self._sentences[sentence_idx]
            w_spans = sent.spans_for_char_range(word.spoken_char_start, word.spoken_char_end)
            if w_spans:
                self._ensure_row_visible(w_spans[0].row + self._row_drift_offset)
            self._render_current_terminal_highlight()

    def _on_drawer_sentence_clicked(self, idx: int) -> None:
        if 0 <= idx < len(self._sentences):
            if self._tts.state in ("playing", "paused", "loading"):
                self._tts.seek_sentence(idx)
            else:
                self._tts.start_sentences(self._sentences, start_index=idx)

    def _refollow_auto_scroll(self) -> None:
        self._manual_scroll_override = False
        self._pill.set_manual_scroll_paused(False)
        if 0 <= self._active_sentence_idx < len(self._sentences):
            row = self._sentences[self._active_sentence_idx].source_row_start + self._row_drift_offset
            self._ensure_row_visible(row, force=True)
            self._render_current_terminal_highlight()

    def _ensure_row_visible(self, buffer_row: int, force: bool = False) -> None:
        if (
            self._session_source != "terminal"
            or self._session_hwnd is None
            or not self._on_session_tab
            or self._session_snapshot is None
            or not self._config.auto_scroll
            or (self._manual_scroll_override and not force)
        ):
            return
        smax = self._session_snapshot.scroll_max
        if smax <= 0:
            return
        vis_rows = max(len(self._live_row_rects), 10)
        vrow = buffer_row - self._live_scroll_val
        comfort_bottom = max(3, int(vis_rows * 0.72))

        if force or vrow < 1 or vrow >= comfort_bottom:
            target_top = max(
                self._session_snapshot.scroll_min,
                min(buffer_row - 4, smax),
            )
            if target_top != self._live_scroll_val and not self._scroll_in_flight:
                self._scroll_in_flight = True
                self._expected_scroll_val = target_top
                self._last_autoscroll_at = time.monotonic()
                fut = self._bridge.scroll_to_line_async(self._session_hwnd, target_top)

                def _scrolled(f: Future) -> None:
                    try:
                        actual = f.result()
                    except Exception:
                        actual = None
                    self._scroll_done.emit(-1 if actual is None else int(actual))

                fut.add_done_callback(_scrolled)

    def _on_scroll_done(self, actual_scroll_val: int) -> None:
        self._scroll_in_flight = False
        self._scroll_settled_at = time.monotonic()
        if actual_scroll_val >= 0:
            self._expected_scroll_val = actual_scroll_val
            self._live_scroll_val = actual_scroll_val
            self._render_current_terminal_highlight()

    def _spans_to_physical_rects(
        self, spans: list[RowHighlightSpan]
    ) -> list[tuple[float, float, float, float]]:
        snap = self._session_snapshot
        if snap is None or not self._live_row_rects or snap.cols <= 0:
            return []
        rects: list[tuple[float, float, float, float]] = []
        for sp in spans:
            actual_row = sp.row + self._row_drift_offset
            # Never paint a highlight box on an empty/whitespace terminal row
            if not (0 <= actual_row < len(snap.lines)) or not snap.lines[actual_row].strip():
                continue
            vrow = actual_row - self._live_scroll_val
            if vrow < 0 or vrow >= len(self._live_row_rects):
                continue
            rx, ry, rw, rh = self._live_row_rects[vrow]
            if rw <= 0 or rh <= 0:
                continue
            c0 = max(0, min(sp.col_start, snap.cols))
            c1 = max(c0 + 1, min(sp.col_end, snap.cols))
            cell_w = rw / float(snap.cols)
            x = rx + c0 * cell_w
            w = min(rw - (x - rx), max(cell_w, (c1 - c0) * cell_w))
            if w > 1.0:
                rects.append((x, ry, w, rh))
        return rects

    def _render_current_terminal_highlight(self) -> None:
        if (
            self._session_source != "terminal"
            or not self._on_session_tab
            or self._active_sentence_idx < 0
            or self._active_sentence_idx >= len(self._sentences)
        ):
            self._overlay.clear_highlights()
            return

        # Only show terminal overlay if Windows Terminal or our own floating UI is active
        fg = get_foreground_hwnd()
        if not (is_windows_terminal_hwnd(fg) or is_hwnd_belonging_to_pid(fg, self._our_pid)):
            self._overlay.hide()
            return

        sent = self._sentences[self._active_sentence_idx]
        sent_rects = self._spans_to_physical_rects(sent.full_sentence_spans())
        word_rects: list[tuple[float, float, float, float]] = []
        if self._active_word is not None:
            w_spans = sent.spans_for_char_range(
                self._active_word.spoken_char_start, self._active_word.spoken_char_end
            )
            word_rects = self._spans_to_physical_rects(w_spans)

        if sent_rects or word_rects:
            self._overlay.set_highlights_physical(sent_rects, word_rects)
        else:
            self._overlay.clear_highlights()

    def shutdown(self) -> None:
        self._focus_timer.stop()
        self._tail_timer.stop()
        self._mic_timer.stop()
        self._hotkeys.stop()
        self._tts.shutdown()
        self._bridge.stop()
        self._overlay.close()
        self._pill.close()
        self._drawer.close()
        self._tray.hide()
        self._app.quit()
