"""Tests for stopping playback when a terminal window or tab is closed (and hiding overlay on switch)."""

from __future__ import annotations

from unittest.mock import MagicMock

from term_reader.app import TermReaderApp
from term_reader.uia.terminal_bridge import PaneGeometry


def _make_stub_app() -> TermReaderApp:
    """Create a lightweight TermReaderApp instance without spawning COM/Qt windows."""
    obj = TermReaderApp.__new__(TermReaderApp)
    obj._session_source = "terminal"
    obj._session_hwnd = 1001
    obj._session_tab_rid = (42, 100, 4, 78)
    obj._session_tab_missing_polls = 0
    obj._on_session_tab = True
    obj._tts = MagicMock()
    obj._tts.state = "playing"
    obj._overlay = MagicMock()
    obj.stop_reading = MagicMock()
    obj._render_current_terminal_highlight = MagicMock()
    return obj


def _geom(
    hwnd: int = 1001,
    active: tuple[int, ...] | None = (42, 100, 4, 78),
    open_rids: frozenset[tuple[int, ...]] = frozenset({(42, 100, 4, 3), (42, 100, 4, 78)}),
) -> PaneGeometry:
    return PaneGeometry(
        hwnd=hwnd,
        pane_rect=(0.0, 0.0, 900.0, 500.0),
        row_rects=[(0.0, 0.0, 900.0, 19.0)],
        scroll_val=0,
        scroll_min=0,
        scroll_max=0,
        timestamp=0.0,
        active_tab_rid=active,
        open_tab_rids=open_rids,
    )


def test_closing_session_tab_stops_reading() -> None:
    app = _make_stub_app()
    # Tab (42, 100, 4, 78) is gone; only (42, 100, 4, 3) remains open
    closed_geom = _geom(
        active=(42, 100, 4, 3),
        open_rids=frozenset({(42, 100, 4, 3)}),
    )
    # Poll 1: awaits confirmation (avoids transient animation glitch)
    assert app._check_session_tab_lifecycle(closed_geom) is True
    app.stop_reading.assert_not_called()
    # Poll 2: confirms tab was closed -> stops playback immediately!
    assert app._check_session_tab_lifecycle(closed_geom) is False
    app.stop_reading.assert_called_once()


def test_switching_tabs_keeps_playing_and_hides_overlay() -> None:
    app = _make_stub_app()
    # User switched to tab (42, 100, 4, 3), while session tab (42, 100, 4, 78) is still open
    switched_geom = _geom(
        active=(42, 100, 4, 3),
        open_rids=frozenset({(42, 100, 4, 3), (42, 100, 4, 78)}),
    )
    assert app._check_session_tab_lifecycle(switched_geom) is True
    app.stop_reading.assert_not_called()
    assert app._on_session_tab is False
    app._overlay.clear_highlights.assert_called_once()

    # Switching back restores highlight rendering
    back_geom = _geom(active=(42, 100, 4, 78))
    assert app._check_session_tab_lifecycle(back_geom) is True
    assert app._on_session_tab is True
    app._render_current_terminal_highlight.assert_called_once()


def test_closing_source_window_stops_reading_immediately(monkeypatch) -> None:
    app = _make_stub_app()
    monkeypatch.setattr("term_reader.app.is_window_alive", lambda _hwnd: False)
    app._poll_window_focus()
    app.stop_reading.assert_called_once()


def test_transient_missing_tab_recovers_without_stopping() -> None:
    app = _make_stub_app()
    missing = _geom(active=(42, 100, 4, 3), open_rids=frozenset({(42, 100, 4, 3)}))
    present = _geom(active=(42, 100, 4, 78))
    assert app._check_session_tab_lifecycle(missing) is True
    assert app._session_tab_missing_polls == 1
    assert app._check_session_tab_lifecycle(present) is True
    assert app._session_tab_missing_polls == 0
    app.stop_reading.assert_not_called()


def test_stale_prescroll_geometry_never_overwrites_live_scroll_val(monkeypatch) -> None:
    app = _make_stub_app()
    app._tracked_wt_hwnd = 1001
    app._our_pid = 9999
    app._pill = MagicMock()
    app._pill.isVisible.return_value = True
    app._live_scroll_val = 2436
    app._expected_scroll_val = 2436
    app._live_row_rects = [(0.0, 0.0, 900.0, 19.0)]
    app._manual_scroll_override = False
    app._scroll_in_flight = False
    app._last_autoscroll_at = 100.0
    app._scroll_settled_at = 100.2  # Auto-scroll settled at t=100.2

    monkeypatch.setattr("term_reader.app.get_foreground_hwnd", lambda: 1001)
    monkeypatch.setattr("term_reader.app.is_windows_terminal_hwnd", lambda h: h == 1001)
    monkeypatch.setattr("term_reader.app.is_window_usable", lambda h: h == 1001)

    # Stale geometry captured at t=100.05 (BEFORE scroll settled!) with OLD scroll_val=2469
    stale_geom = PaneGeometry(
        hwnd=1001,
        pane_rect=(0.0, 0.0, 900.0, 500.0),
        row_rects=[(0.0, 0.0, 900.0, 19.0)],
        scroll_val=2469,
        scroll_min=0,
        scroll_max=2469,
        timestamp=100.05,
        active_tab_rid=(42, 100, 4, 78),
        open_tab_rids=frozenset({(42, 100, 4, 78)}),
    )
    app._on_geometry_ready(stale_geom)
    # Must NOT revert _live_scroll_val back to 2469 or trigger manual_scroll_override!
    assert app._live_scroll_val == 2436
    assert app._manual_scroll_override is False
