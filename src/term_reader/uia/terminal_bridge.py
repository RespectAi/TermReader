"""Dedicated STA COM UIA v3 bridge for Windows Terminal (TermControl + ScrollBar)."""

from __future__ import annotations

import logging
import queue
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, Callable

from wcwidth import wcwidth

logger = logging.getLogger(__name__)

# UIA Property, Pattern, ControlType, TextUnit, and Attribute IDs (verified against UIAutomationClient.h)
UIA_CONTROL_TYPE_PROPERTY_ID = 30003
UIA_CLASS_NAME_PROPERTY_ID = 30012
UIA_IS_RANGE_VALUE_PATTERN_AVAILABLE_ID = 30033
UIA_TEXT_PATTERN_ID = 10014
UIA_RANGE_VALUE_PATTERN_ID = 10003
UIA_SELECTION_ITEM_PATTERN_ID = 10010
UIA_FOREGROUND_COLOR_ATTRIBUTE_ID = 40008
UIA_TAB_ITEM_CONTROL_TYPE_ID = 50019
TEXT_UNIT_LINE = 3
TREE_SCOPE_DESCENDANTS = 4

CLSID_CUIAutomation8 = "{e22ad333-b25f-460c-83d0-0581107395c9}"
CLSID_CUIAutomation = "{ff48dba4-60ef-4201-aa87-54103eef594e}"


def display_width(text: str) -> int:
    """Return monospace terminal column width of a string using wcwidth."""
    total = 0
    for ch in text:
        w = wcwidth(ch)
        total += w if w > 0 else 0
    return total


@dataclass(frozen=True)
class TerminalSnapshot:
    """Point-in-time snapshot of an active Windows Terminal pane."""

    hwnd: int
    pane_rect: tuple[float, float, float, float]       # physical (x, y, w, h)
    row_rects: list[tuple[float, float, float, float]] # physical rects for visible rows
    lines: list[str]                                   # DocumentRange lines (0-indexed)
    cols: int                                          # terminal grid column count
    scroll_val: int                                    # exact top visible line index
    scroll_min: int
    scroll_max: int                                    # 0 when in alternate TUI buffer / no scroll
    selection_text: str | None                         # non-empty only if text is highlighted
    selection_rects: list[tuple[float, float, float, float]]
    timestamp: float
    thought_rows: frozenset[int] = frozenset()         # exact buffer rows verified dim thought color via UIA
    active_tab_rid: tuple[int, ...] | None = None      # UIA RuntimeId of currently selected WT TabItem
    open_tab_rids: frozenset[tuple[int, ...]] = frozenset()  # UIA RuntimeIds of all open WT TabItems

    @property
    def visible_rows(self) -> int:
        return len(self.row_rects)

    @property
    def is_alternate_buffer(self) -> bool:
        return self.scroll_max <= 0 and len(self.lines) <= max(self.visible_rows, 1) + 2

    def cell_width_for_row(self, visible_row_idx: int) -> float:
        if 0 <= visible_row_idx < len(self.row_rects) and self.cols > 0:
            return self.row_rects[visible_row_idx][2] / float(self.cols)
        return 9.0

    def line_col_span_to_physical_rect(
        self, buffer_row: int, col_start: int, col_end: int, live_scroll_val: int | None = None
    ) -> tuple[float, float, float, float] | None:
        """Convert (buffer_row, col_start, col_end) into a physical screen pixel rect if visible."""
        sval = self.scroll_val if live_scroll_val is None else live_scroll_val
        vrow = buffer_row - sval
        if vrow < 0 or vrow >= len(self.row_rects):
            return None
        rx, ry, rw, rh = self.row_rects[vrow]
        if self.cols <= 0 or rw <= 0 or rh <= 0:
            return None
        c0 = max(0, min(col_start, self.cols))
        c1 = max(c0 + 1, min(col_end, self.cols))
        cell_w = rw / float(self.cols)
        x = rx + c0 * cell_w
        w = max(cell_w, (c1 - c0) * cell_w)
        # Clamp within row rect
        if x + w > rx + rw:
            w = max(2.0, rx + rw - x)
        return (x, ry, w, rh)


@dataclass(frozen=True)
class PaneGeometry:
    """Lightweight geometry & scroll state without copying the entire DocumentRange text."""

    hwnd: int
    pane_rect: tuple[float, float, float, float]
    row_rects: list[tuple[float, float, float, float]]
    scroll_val: int
    scroll_min: int
    scroll_max: int
    timestamp: float
    active_tab_rid: tuple[int, ...] | None = None
    open_tab_rids: frozenset[tuple[int, ...]] = frozenset()


def _parse_bounding_rects(raw_rects: Any) -> list[tuple[float, float, float, float]]:
    if not raw_rects:
        return []
    vals = list(raw_rects)
    out: list[tuple[float, float, float, float]] = []
    for i in range(0, len(vals) - 3, 4):
        x, y, w, h = float(vals[i]), float(vals[i + 1]), float(vals[i + 2]), float(vals[i + 3])
        if w > 0 and h > 0:
            out.append((x, y, w, h))
    return out


def _rect_struct_to_tuple(r: Any) -> tuple[float, float, float, float]:
    left = float(r.left)
    top = float(r.top)
    width = float(r.right - r.left)
    height = float(r.bottom - r.top)
    return (left, top, width, height)


class _UIAComSession:
    """Lives exclusively inside the STA COM thread of TerminalBridge."""

    def __init__(self) -> None:
        import comtypes
        import comtypes.client

        self._comtypes = comtypes
        self._uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
        try:
            self._uia = comtypes.client.CreateObject(
                CLSID_CUIAutomation8, interface=self._uia_mod.IUIAutomation
            )
        except Exception:
            self._uia = comtypes.client.CreateObject(
                CLSID_CUIAutomation, interface=self._uia_mod.IUIAutomation
            )
        self._cond_term = self._uia.CreatePropertyCondition(
            getattr(self._uia_mod, "UIA_ClassNamePropertyId", UIA_CLASS_NAME_PROPERTY_ID),
            "TermControl",
        )
        self._cond_rv = self._uia.CreatePropertyCondition(
            getattr(
                self._uia_mod,
                "UIA_IsRangeValuePatternAvailablePropertyId",
                UIA_IS_RANGE_VALUE_PATTERN_AVAILABLE_ID,
            ),
            True,
        )
        self._cond_tab = self._uia.CreatePropertyCondition(
            getattr(
                self._uia_mod,
                "UIA_ControlTypePropertyId",
                UIA_CONTROL_TYPE_PROPERTY_ID,
            ),
            getattr(
                self._uia_mod,
                "UIA_TabItemControlTypeId",
                UIA_TAB_ITEM_CONTROL_TYPE_ID,
            ),
        )

    def _read_tab_state(
        self, win_el: Any
    ) -> tuple[tuple[int, ...] | None, frozenset[tuple[int, ...]]]:
        """Return (active_tab_runtime_id, all_open_tab_runtime_ids) for a Windows Terminal window."""
        if not win_el:
            return None, frozenset()
        try:
            tab_arr = win_el.FindAll(TREE_SCOPE_DESCENDANTS, self._cond_tab)
        except Exception:
            return None, frozenset()
        if not tab_arr or tab_arr.Length == 0:
            return None, frozenset()

        open_rids: set[tuple[int, ...]] = set()
        active_rid: tuple[int, ...] | None = None
        for idx in range(tab_arr.Length):
            el = tab_arr.GetElement(idx)
            try:
                rid = tuple(int(x) for x in el.GetRuntimeId())
            except Exception:
                continue
            if not rid:
                continue
            open_rids.add(rid)
            if active_rid is None:
                try:
                    pat = el.GetCurrentPattern(UIA_SELECTION_ITEM_PATTERN_ID)
                    if pat:
                        sp = pat.QueryInterface(
                            self._uia_mod.IUIAutomationSelectionItemPattern
                        )
                        if sp.CurrentIsSelected:
                            active_rid = rid
                except Exception:
                    pass
        return active_rid, frozenset(open_rids)

    def _find_active_term_and_scrollbar(
        self, hwnd: int
    ) -> tuple[Any | None, Any | None, Any | None]:
        win_el = self._uia.ElementFromHandle(hwnd)
        if not win_el:
            return None, None, None
        term_arr = win_el.FindAll(TREE_SCOPE_DESCENDANTS, self._cond_term)
        if not term_arr or term_arr.Length == 0:
            return win_el, None, None

        candidates: list[tuple[Any, tuple[float, float, float, float], bool]] = []
        for idx in range(term_arr.Length):
            el = term_arr.GetElement(idx)
            try:
                rect = _rect_struct_to_tuple(el.CurrentBoundingRectangle)
            except Exception:
                continue
            if rect[2] < 20 or rect[3] < 20:
                continue
            focused = False
            try:
                focused = bool(el.CurrentHasKeyboardFocus)
            except Exception:
                pass
            candidates.append((el, rect, focused))

        if not candidates:
            return win_el, None, None

        # Prefer focused TermControl; otherwise pick the largest visible pane
        candidates.sort(key=lambda item: (item[2], item[1][2] * item[1][3]), reverse=True)
        chosen_el, chosen_rect, _ = candidates[0]

        # Match vertical ScrollBar closest to chosen TermControl's right edge & vertical overlap
        sb_el = None
        rv_arr = win_el.FindAll(TREE_SCOPE_DESCENDANTS, self._cond_rv)
        if rv_arr and rv_arr.Length > 0:
            best_score = float("inf")
            tx, ty, tw, th = chosen_rect
            t_right = tx + tw
            t_bottom = ty + th
            for idx in range(rv_arr.Length):
                cand = rv_arr.GetElement(idx)
                try:
                    name = (cand.CurrentName or "").lower()
                    srect = _rect_struct_to_tuple(cand.CurrentBoundingRectangle)
                except Exception:
                    continue
                sx, sy, sw, sh = srect
                if sh <= 0 or (name and "horizontal" in name):
                    continue
                # Vertical overlap with TermControl
                overlap = min(t_bottom, sy + sh) - max(ty, sy)
                if overlap <= 0:
                    continue
                # Distance from right edge of TermControl
                edge_dist = abs(sx - t_right)
                score = edge_dist - (1000.0 if name == "vertical" else 0.0) - overlap * 0.1
                if score < best_score:
                    best_score = score
                    sb_el = cand

        return win_el, chosen_el, sb_el

    def _read_scrollbar_values(self, sb_el: Any | None) -> tuple[int, int, int]:
        if sb_el is None:
            return (0, 0, 0)
        try:
            pat = sb_el.GetCurrentPattern(UIA_RANGE_VALUE_PATTERN_ID)
            if not pat:
                return (0, 0, 0)
            rv = pat.QueryInterface(self._uia_mod.IUIAutomationRangeValuePattern)
            return (
                int(round(rv.CurrentValue)),
                int(round(rv.CurrentMinimum)),
                int(round(rv.CurrentMaximum)),
            )
        except Exception:
            return (0, 0, 0)

    def capture_snapshot(self, hwnd: int) -> TerminalSnapshot | None:
        win_el, tc, sb = self._find_active_term_and_scrollbar(hwnd)
        if tc is None:
            return None

        active_tab_rid, open_tab_rids = self._read_tab_state(win_el)
        pane_rect = _rect_struct_to_tuple(tc.CurrentBoundingRectangle)
        pat = tc.GetCurrentPattern(UIA_TEXT_PATTERN_ID)
        if not pat:
            return None
        tp = pat.QueryInterface(self._uia_mod.IUIAutomationTextPattern)
        dr = tp.DocumentRange
        raw_text = dr.GetText(-1) or ""
        lines = raw_text.splitlines()
        row_rects = _parse_bounding_rects(dr.GetBoundingRectangles())

        scroll_val, scroll_min, scroll_max = self._read_scrollbar_values(sb)

        # Infer exact terminal columns from visible lines (WT pads every row to column width)
        visible_slice = lines[scroll_val : scroll_val + max(len(row_rects), 1)]
        cols = 0
        for ln in visible_slice:
            w = display_width(ln)
            if w > cols:
                cols = w
        if cols <= 0 and lines:
            cols = max((display_width(ln) for ln in lines[-30:]), default=80)
        if cols <= 0:
            cols = 80

        # Active user selection (ignore empty caret range)
        selection_text: str | None = None
        selection_rects: list[tuple[float, float, float, float]] = []
        try:
            sel_arr = tp.GetSelection()
            if sel_arr and sel_arr.Length > 0:
                sr = sel_arr.GetElement(0)
                stxt = sr.GetText(-1) or ""
                if stxt.strip():
                    selection_text = stxt
                    selection_rects = _parse_bounding_rects(sr.GetBoundingRectangles())
        except Exception:
            pass

        # Detect exact multi-paragraph agent thought rows via UIA foreground color
        thought_rows = self._detect_dim_thought_rows(dr, lines)

        return TerminalSnapshot(
            hwnd=hwnd,
            pane_rect=pane_rect,
            row_rects=row_rects,
            lines=lines,
            cols=cols,
            scroll_val=scroll_val,
            scroll_min=scroll_min,
            scroll_max=scroll_max,
            selection_text=selection_text,
            selection_rects=selection_rects,
            timestamp=time.monotonic(),
            thought_rows=thought_rows,
            active_tab_rid=active_tab_rid,
            open_tab_rids=open_tab_rids,
        )

    def _detect_dim_thought_rows(self, doc_range: Any, lines: list[str]) -> frozenset[int]:
        """Identify exact buffer rows belonging to dim-colored verbose agent thought blocks.

        Windows Terminal exposes exact RGB foreground color via UIA_ForegroundColorAttributeId.
        When a `▾ Thought for ...` / `▾ Thinking (...)` header appears in the recent buffer,
        every line immediately below it sharing that exact dim foreground color belongs to the
        thought block, ending precisely where the color switches back to normal bright output.
        """
        import re

        hdr_re = re.compile(
            r"^\s*[▾▸▼▶]\s*(?:Thought\s+for\s+\d|Thinking(?:\s*\(\d|\s*\.\.\.|\s*:|\s+for\s+\d))",
            re.IGNORECASE,
        )
        n = len(lines)
        scan_start = max(0, n - 320)
        header_rows = [r for r in range(scan_start, n) if hdr_re.match(lines[r])]
        if not header_rows:
            return frozenset()

        # Safeguard for pure monochrome themes: sample a bright/normal output line near the bottom.
        # If thoughts and normal output have the exact same RGB color, return empty and let
        # structural thought heuristics handle it so we NEVER swallow normal output in any theme.
        normal_fg: int | None = None
        for r in range(n - 1, scan_start - 1, -1):
            s = lines[r].strip()
            if (
                len(s) >= 20
                and not s.startswith(("─", "═", ">", "❯", "›", "●", "○", "▾", "▸"))
                and "esc to cancel" not in s.lower()
                and "gemini neon" not in s.lower()
                and "gpt-" not in s.lower()
            ):
                try:
                    nr = doc_range.FindText(s[:28], True, False)
                    val = nr.GetAttributeValue(UIA_FOREGROUND_COLOR_ATTRIBUTE_ID) if nr else None
                    if isinstance(val, int):
                        normal_fg = val
                        break
                except Exception:
                    continue

        found: set[int] = set()
        for hrow in header_rows:
            snippet = lines[hrow].strip()[:36]
            if len(snippet) < 6:
                continue
            try:
                hrange = doc_range.FindText(snippet, True, False)
                if not hrange:
                    continue
                thought_fg = hrange.GetAttributeValue(UIA_FOREGROUND_COLOR_ATTRIBUTE_ID)
                if not isinstance(thought_fg, int):
                    continue
            except Exception:
                continue

            # If theme renders thoughts and normal output in the exact same color (monochrome),
            # bail out safely for this header so structural heuristics take over.
            if normal_fg is not None and thought_fg == normal_fg:
                continue

            found.add(hrow)

            # Walk downward through subsequent paragraphs and check each paragraph's foreground color
            r = hrow + 1
            while r < n:
                raw = lines[r].rstrip()
                stripped = raw.strip()
                if not stripped:
                    r += 1
                    continue
                # Stop at rules, user prompts, or tool badges
                if stripped.startswith(("─", "═", ">", "❯", "›", "●", "○", "▾", "▸")):
                    break
                # Query foreground color of this paragraph's first line
                probe = stripped[:28]
                try:
                    pr = doc_range.FindText(probe, True, False)
                    fg = pr.GetAttributeValue(UIA_FOREGROUND_COLOR_ATTRIBUTE_ID) if pr else None
                except Exception:
                    fg = None
                if fg == thought_fg:
                    # Mark this entire contiguous paragraph as dim thought rows
                    while r < n and lines[r].strip():
                        found.add(r)
                        r += 1
                else:
                    # Foreground color switched back to normal output text!
                    break
        return frozenset(found)

    def capture_geometry(self, hwnd: int, include_tabs: bool = False) -> PaneGeometry | None:
        win_el, tc, sb = self._find_active_term_and_scrollbar(hwnd)
        if tc is None:
            return None
        active_tab_rid, open_tab_rids = (
            self._read_tab_state(win_el) if include_tabs else (None, frozenset())
        )
        pane_rect = _rect_struct_to_tuple(tc.CurrentBoundingRectangle)
        row_rects: list[tuple[float, float, float, float]] = []
        try:
            pat = tc.GetCurrentPattern(UIA_TEXT_PATTERN_ID)
            if pat:
                tp = pat.QueryInterface(self._uia_mod.IUIAutomationTextPattern)
                row_rects = _parse_bounding_rects(tp.DocumentRange.GetBoundingRectangles())
        except Exception:
            pass
        scroll_val, scroll_min, scroll_max = self._read_scrollbar_values(sb)
        return PaneGeometry(
            hwnd=hwnd,
            pane_rect=pane_rect,
            row_rects=row_rects,
            scroll_val=scroll_val,
            scroll_min=scroll_min,
            scroll_max=scroll_max,
            timestamp=time.monotonic(),
            active_tab_rid=active_tab_rid,
            open_tab_rids=open_tab_rids,
        )

    def scroll_to_line(self, hwnd: int, target_row: int) -> int | None:
        _, _, sb = self._find_active_term_and_scrollbar(hwnd)
        if sb is None:
            return None
        try:
            pat = sb.GetCurrentPattern(UIA_RANGE_VALUE_PATTERN_ID)
            if not pat:
                return None
            rv = pat.QueryInterface(self._uia_mod.IUIAutomationRangeValuePattern)
            smin = int(round(rv.CurrentMinimum))
            smax = int(round(rv.CurrentMaximum))
            if smax <= smin:
                return smin
            clamped = max(smin, min(int(target_row), smax))
            rv.SetValue(float(clamped))
            return clamped
        except Exception as exc:
            logger.debug("scroll_to_line failed: %s", exc)
            return None


class TerminalBridge:
    """Thread-safe async/sync facade over the dedicated STA COM UIA worker thread."""

    def __init__(self) -> None:
        self._tasks: queue.Queue[tuple[Callable[[_UIAComSession], Any], Future[Any]] | None] = (
            queue.Queue()
        )
        self._thread: threading.Thread | None = None
        self._started = threading.Event()
        self._init_error: Exception | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._started.clear()
        self._init_error = None
        self._thread = threading.Thread(target=self._run, name="TermReader-UIA", daemon=True)
        self._thread.start()
        self._started.wait(timeout=10.0)
        if self._init_error is not None:
            raise self._init_error

    def stop(self) -> None:
        if self._thread and self._thread.is_alive():
            self._tasks.put(None)
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        import comtypes

        comtypes.CoInitialize()
        try:
            session = _UIAComSession()
        except Exception as exc:
            self._init_error = exc
            self._started.set()
            comtypes.CoUninitialize()
            return
        self._started.set()
        try:
            while True:
                item = self._tasks.get()
                if item is None:
                    break
                fn, fut = item
                if fut.set_running_or_notify_cancel():
                    try:
                        res = fn(session)
                        fut.set_result(res)
                    except Exception as exc:
                        logger.debug("UIA task error: %s", exc)
                        fut.set_exception(exc)
        finally:
            comtypes.CoUninitialize()

    def submit(self, fn: Callable[[_UIAComSession], Any]) -> Future[Any]:
        fut: Future[Any] = Future()
        self._tasks.put((fn, fut))
        return fut

    def capture_snapshot_async(self, hwnd: int) -> Future[TerminalSnapshot | None]:
        return self.submit(lambda s: s.capture_snapshot(hwnd))

    def capture_snapshot(self, hwnd: int, timeout: float = 3.0) -> TerminalSnapshot | None:
        try:
            return self.capture_snapshot_async(hwnd).result(timeout=timeout)
        except Exception as exc:
            logger.debug("capture_snapshot failed: %s", exc)
            return None

    def capture_geometry_async(
        self, hwnd: int, include_tabs: bool = False
    ) -> Future[PaneGeometry | None]:
        return self.submit(lambda s: s.capture_geometry(hwnd, include_tabs=include_tabs))

    def scroll_to_line_async(self, hwnd: int, target_row: int) -> Future[int | None]:
        return self.submit(lambda s: s.scroll_to_line(hwnd, target_row))

    def scroll_to_line(self, hwnd: int, target_row: int, timeout: float = 1.5) -> int | None:
        try:
            return self.scroll_to_line_async(hwnd, target_row).result(timeout=timeout)
        except Exception:
            return None
