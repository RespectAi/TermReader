"""Universal response block detector and Markdown artifact extractor for Windows Terminal."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import unquote

from term_reader.uia.terminal_bridge import TerminalSnapshot, display_width

# Horizontal dividers / box rules (6+ repeated rule chars)
_RULE_LINE_RE = re.compile(r"^[\s─═━\-_=·•~│┌┐└┘├┤┬┴┼╭╮╰╯]+$")
_HAS_RULE_CHARS_RE = re.compile(r"[─═━\-_=]{6,}")

# Interactive CLI status / chrome footers (agy, codex, claude, general TUIs)
_FOOTER_CHROME_RE = re.compile(
    r"(?i)("
    r"\besc\s+to\s+(cancel|interrupt|stop|exit)\b|"
    r"\(ctrl\+[a-z]\s+to\s+expand\)|"
    r"\bctrl\+[a-z]\s+to\s+(expand|exit|cancel|toggle)\b|"
    r"\bshift\+tab\b|"
    r"\?\s+for\s+(shortcuts|help)\b|"
    r"·\s*\d{1,3}%|"
    r"·\s*\d+\s*task\(s\)|"
    r"\bcontext\s+(left|remaining|used)\b|"
    r"\baccept\s+edits\b|"
    r"^\s*[●○]\s+\[\d{2}:\d{2}:\d{2}\]|"
    r"^\s*[└├]\s*Tip\s*:|"
    # Antigravity / Codex / Claude model & status bar footers
    r"\bGemini\s+(?:Neon|Pro|Flash|Ultra|Carbon|Hydrogen|Helium)\b.*·|"
    r"\bGPT-[456][A-Za-z0-9.\-]*\b.*·|"
    r"\bClaude\s+(?:Opus|Sonnet|Haiku)\b.*·|"
    r"↓\s*Back\s+to\s+bottom|"
    r"\bEarlier\s+messages\s+available\b|"
    r"\benter/esc\s+latest\b|"
    r"^\s*Worked\s+for\s+\d+[hms]"
    r")"
)

# Active spinner / progress lines at bottom of terminal
_SPINNER_LINE_RE = re.compile(
    r"^\s*[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏❅❄✳✶✻✽∗*●○◐◓◑◒⣾⣽⣻⢿⡿⣟⣯⣷]\s+"
    r"(Running|Thinking|Working|Searching|Reading|Writing|Editing|Planning|Waiting|Generating|Compiling|Analyzing)"
)

# Empty shell/agent input prompt or interactive placeholder prompt at bottom
_EMPTY_PROMPT_RE = re.compile(
    r"^\s*(?:"
    r"PS\s+[A-Za-z]:\\[^>]*>\s*$|"
    r"[A-Za-z]:\\[^>]*>\s*$|"
    r"[\w.-]+@[\w.-]+:[^$#]*[$#]\s*$|"
    r"[>❯›$%#]\s*$|"
    r"[>❯›]\s*(?:Ask\s+(?:Codex|Claude|Gemini|anything)|Type\s+a\s+message|Send\s+a\s+message|Message\s+).*$"
    r")",
    re.IGNORECASE,
)

# User turn / command prompt boundary (with actual user input text after it)
_SHELL_COMMAND_PROMPT_RE = re.compile(
    r"^(?:"
    r"PS\s+[A-Za-z]:\\[^>]*>\s*\S|"
    r"[A-Za-z]:\\[^>]*>\s*\S|"
    r"[\w.-]+@[\w.-]+:[^$#]*[$#]\s+\S|"
    r"❯\s+\S"
    r")"
)

# CLI agent user message prompt (>, ›, You:, User:) — excludes Markdown callouts `> [!NOTE]`
_AGENT_USER_PROMPT_RE = re.compile(
    r"^(?:"
    r"[>›]\s+(?!\[!(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION)\])\S|"
    r"(?:You|User)\s*:\s+\S"
    r")"
)

# Artifact / Markdown file path detection
_FILE_URI_MD_RE = re.compile(r"file:///([A-Za-z]:/[^\s\)\]>\"']+\.(?:md|markdown))", re.IGNORECASE)
_WIN_PATH_MD_RE = re.compile(
    r"(?<![A-Za-z0-9_])([A-Za-z]:\\[^\r\n<>\"'|*?\)\]]+\.(?:md|markdown))", re.IGNORECASE
)


@dataclass(frozen=True)
class GridLine:
    """A single terminal buffer line with its exact 0-based buffer row index."""

    row: int
    text: str
    col_offset: int = 0


@dataclass(frozen=True)
class DetectedBlock:
    """Extracted output block ready for Smart Prose cleaning and reading."""

    source: Literal["selection", "latest_reply", "visible_screen", "artifact"]
    label: str
    lines: list[GridLine]
    start_row: int
    end_row: int
    artifact_paths: list[str]


def is_rule_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return False
    return bool(_RULE_LINE_RE.match(s) and _HAS_RULE_CHARS_RE.search(s))


def is_bottom_chrome(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    if is_rule_line(s):
        return True
    if _FOOTER_CHROME_RE.search(s):
        return True
    if _SPINNER_LINE_RE.match(s):
        return True
    if _EMPTY_PROMPT_RE.match(s):
        return True
    return False


def strip_bottom_chrome_index(lines: list[str]) -> int:
    """Return the index of the last meaningful content line above bottom TUI chrome.

    Handles both single footer lines and rule-framed input boxes used by agy/codex/claude:
        ────────────────────
        > prompt text
        ────────────────────
        esc to cancel ... 47%
    Returns -1 if no meaningful content exists.
    """
    n = len(lines)
    if n == 0:
        return -1

    end = n - 1
    # Pass 1: peel trailing blank lines, footers, empty prompts, spinners
    while end >= 0 and is_bottom_chrome(lines[end]):
        end -= 1

    # Pass 2: check if we stopped right inside a rule-framed bottom input box (even a long
    # multi-line draft typed/pasted by the user while TermReader is running!).
    # An input box sits IMMEDIATELY above its closing rule (`lines[end + 1]`) and has
    # contiguous non-blank lines starting with `>` / `❯` / `›` directly beneath its opening rule.
    if end >= 0 and (end + 1) < n and is_rule_line(lines[end + 1]):
        search_min = max(0, end - 50)
        opening_rule = -1
        for i in range(end, search_min - 1, -1):
            s = lines[i].strip()
            if not s or s.startswith(("● ", "○ ", "▾ ", "▸ ")):
                break
            if is_rule_line(lines[i]):
                opening_rule = i
                break
        if opening_rule != -1:
            box_slice = [
                lines[j].strip() for j in range(opening_rule + 1, end + 1) if lines[j].strip()
            ]
            if not box_slice or box_slice[0].startswith((">", "❯", "›")):
                end = opening_rule - 1
                while end >= 0 and is_bottom_chrome(lines[end]):
                    end -= 1

    return end


def extract_artifact_paths(lines: list[str], verify_exists: bool = True) -> list[str]:
    """Find deduplicated Markdown artifact file paths mentioned in terminal lines."""
    found: list[str] = []
    seen: set[str] = set()
    joined = "\n".join(line.rstrip() for line in lines)

    candidates: list[str] = []
    for m in _FILE_URI_MD_RE.finditer(joined):
        candidates.append(unquote(m.group(1)).replace("/", "\\"))
    for m in _WIN_PATH_MD_RE.finditer(joined):
        candidates.append(m.group(1).strip())

    for raw in candidates:
        cleaned = raw.rstrip(".,;:!?`'\"")
        try:
            p = Path(cleaned)
            if verify_exists and not p.is_file():
                continue
            key = str(p).lower()
            if key not in seen:
                seen.add(key)
                found.append(str(p))
        except OSError:
            continue
    return found


def _locate_selection(snapshot: TerminalSnapshot) -> DetectedBlock | None:
    sel = snapshot.selection_text
    if not sel or not sel.strip():
        return None
    sel_lines = sel.splitlines()
    while sel_lines and not sel_lines[0].strip():
        sel_lines.pop(0)
    while sel_lines and not sel_lines[-1].strip():
        sel_lines.pop()
    if not sel_lines:
        return None

    first_needle = sel_lines[0].strip()
    total = len(snapshot.lines)
    # Search visible viewport first, then outward across full buffer
    vis_start = max(0, snapshot.scroll_val - 2)
    vis_end = min(total, snapshot.scroll_val + max(snapshot.visible_rows, 25) + 2)
    candidate_rows = list(range(vis_start, vis_end)) + [
        r for r in range(total - 1, -1, -1) if not (vis_start <= r < vis_end)
    ]

    matched_start: int | None = None
    first_col_offset = 0
    for r in candidate_rows:
        row_str = snapshot.lines[r]
        idx = row_str.find(first_needle)
        if idx == -1:
            continue
        # Verify subsequent lines match if multi-line selection
        ok = True
        for k in range(1, min(len(sel_lines), 4)):
            if r + k >= total:
                ok = False
                break
            nxt = sel_lines[k].strip()
            if nxt and nxt not in snapshot.lines[r + k]:
                ok = False
                break
        if ok:
            matched_start = r
            first_col_offset = display_width(row_str[:idx])
            break

    grid_lines: list[GridLine] = []
    if matched_start is not None:
        for k, sline in enumerate(sel_lines):
            row_idx = matched_start + k
            text = sline.rstrip()
            col_off = first_col_offset if k == 0 else 0
            if k == 0:
                # Preserve exact substring from buffer so column alignment matches screen
                raw_row = snapshot.lines[row_idx].rstrip()
                idx = raw_row.find(first_needle)
                if idx != -1:
                    col_off = display_width(raw_row[:idx])
                    text = sline.strip() if len(sel_lines) == 1 else raw_row[idx:]
            grid_lines.append(GridLine(row=row_idx, text=text, col_offset=col_off))
        start_row = matched_start
        end_row = matched_start + len(sel_lines) - 1
    else:
        # Fallback if selection couldn't be re-located in buffer
        base = snapshot.scroll_val
        for k, sline in enumerate(sel_lines):
            grid_lines.append(GridLine(row=base + k, text=sline.rstrip(), col_offset=0))
        start_row = base
        end_row = base + len(sel_lines) - 1

    artifacts = extract_artifact_paths([gl.text for gl in grid_lines])
    return DetectedBlock(
        source="selection",
        label=f"Selection ({len(grid_lines)} line{'s' if len(grid_lines) != 1 else ''})",
        lines=grid_lines,
        start_row=start_row,
        end_row=end_row,
        artifact_paths=artifacts,
    )


def detect_block(
    snapshot: TerminalSnapshot,
    mode: Literal["auto", "visible"] = "auto",
    max_lines: int = 400,
    verify_artifact_paths: bool = True,
) -> DetectedBlock | None:
    """Detect the best text block to read from a Windows Terminal snapshot.

    Priority in 'auto' mode:
      1. Active user selection in Windows Terminal
      2. Latest agent reply / command output block (above bottom TUI chrome)
      3. Visible viewport fallback
    """
    if not snapshot.lines:
        return None

    # Priority 1: Active selection
    if mode == "auto":
        sel_block = _locate_selection(snapshot)
        if sel_block is not None:
            return sel_block

    total = len(snapshot.lines)
    vis_start = max(0, min(snapshot.scroll_val, total - 1))
    vis_count = max(snapshot.visible_rows, 24)
    vis_end = min(total - 1, vis_start + vis_count - 1)

    if mode == "visible":
        raw_slice = snapshot.lines[vis_start : vis_end + 1]
        trimmed_rel_end = strip_bottom_chrome_index(raw_slice)
        if trimmed_rel_end < 0:
            return None
        actual_end = vis_start + trimmed_rel_end
        actual_start = vis_start
        while actual_start <= actual_end and not snapshot.lines[actual_start].strip():
            actual_start += 1
        grid_lines = [
            GridLine(row=r, text=snapshot.lines[r].rstrip())
            for r in range(actual_start, actual_end + 1)
        ]
        artifacts = extract_artifact_paths(
            [gl.text for gl in grid_lines], verify_exists=verify_artifact_paths
        )
        return DetectedBlock(
            source="visible_screen",
            label=f"Visible ({len(grid_lines)} lines)",
            lines=grid_lines,
            start_row=actual_start,
            end_row=actual_end,
            artifact_paths=artifacts,
        )

    # Priority 2: For alternate-screen TUIs (e.g., Codex, vim, less), strictly scope to
    # visible viewport rows so we NEVER read stale/unrendered off-screen lines.
    if snapshot.is_alternate_buffer:
        vis_slice = snapshot.lines[vis_start : vis_end + 1]
        rel_end = strip_bottom_chrome_index(vis_slice)
        if rel_end < 0:
            return None
        end_row = vis_start + rel_end
        scan_floor = vis_start
    else:
        # Strip bottom chrome across full buffer
        end_row = strip_bottom_chrome_index(snapshot.lines)
        if end_row < 0:
            return None
        scan_floor = max(0, end_row - max_lines)

    # Walk upward from end_row to find the most recent user prompt / command boundary
    in_fence = False
    boundary_row = -1
    non_empty_seen = 0

    for r in range(end_row, scan_floor - 1, -1):
        raw = snapshot.lines[r].rstrip()
        stripped = raw.strip()

        if stripped.startswith("```"):
            in_fence = not in_fence
            non_empty_seen += 1
            continue

        if in_fence:
            non_empty_seen += 1
            continue

        # Only accept a prompt boundary once we have at least 1 meaningful line below it
        if non_empty_seen >= 1 and not _EMPTY_PROMPT_RE.match(raw):
            if _SHELL_COMMAND_PROMPT_RE.match(raw):
                boundary_row = r
                break
            if _AGENT_USER_PROMPT_RE.match(raw):
                # Distinguish CLI agent user-turn prompt from Markdown blockquote:
                # Agent prompts are typically preceded by a blank line or horizontal divider
                # and NOT immediately followed by another blockquote line with identical indent
                prev_line = snapshot.lines[r - 1].strip() if r > 0 else ""
                next_line = snapshot.lines[r + 1].strip() if r + 1 <= end_row else ""
                is_markdown_quote_run = next_line.startswith("> ") and not is_rule_line(prev_line)
                if (not prev_line or is_rule_line(prev_line)) and not is_markdown_quote_run:
                    boundary_row = r
                    break

        if stripped and not is_rule_line(stripped) and not is_bottom_chrome(stripped):
            non_empty_seen += 1

    if boundary_row != -1:
        start_row = boundary_row + 1
        # If the user prompt wrapped onto multiple indented continuation lines
        # (e.g. agy/codex/claude render `> first line` followed by `  continuation...`),
        # skip all contiguous continuation lines until a blank line, divider, or new block.
        boundary_raw = snapshot.lines[boundary_row].rstrip()
        if _AGENT_USER_PROMPT_RE.match(boundary_raw):
            while start_row <= end_row:
                cand_raw = snapshot.lines[start_row].rstrip()
                cand_strip = cand_raw.strip()
                if not cand_strip or is_rule_line(cand_strip):
                    break
                # Stop if we hit a thought header, tool badge, or unindented assistant heading
                if not cand_raw.startswith("  ") or cand_strip.startswith(
                    ("▾", "▸", "●", "○", "✓", "✗", "#", "```")
                ):
                    break
                start_row += 1

        # Skip leading blanks or closing divider directly below the user prompt
        while start_row <= end_row and (
            not snapshot.lines[start_row].strip() or is_rule_line(snapshot.lines[start_row])
        ):
            start_row += 1
        source: Literal["latest_reply", "visible_screen"] = "latest_reply"
    else:
        # No clear prompt boundary found: fall back to visible viewport (or tail up to 80 lines)
        start_row = vis_start if vis_start <= end_row else max(0, end_row - 79)
        while start_row <= end_row and not snapshot.lines[start_row].strip():
            start_row += 1
        source = "visible_screen"

    if start_row > end_row:
        return None

    grid_lines = [
        GridLine(row=r, text=snapshot.lines[r].rstrip()) for r in range(start_row, end_row + 1)
    ]
    artifacts = extract_artifact_paths(
        [gl.text for gl in grid_lines], verify_exists=verify_artifact_paths
    )
    label_prefix = "Latest Reply" if source == "latest_reply" else "Visible"
    return DetectedBlock(
        source=source,
        label=f"{label_prefix} ({len(grid_lines)} lines)",
        lines=grid_lines,
        start_row=start_row,
        end_row=end_row,
        artifact_paths=artifacts,
    )
