"""Smart Prose Mode text cleaner, sentence splitter, and exact character-to-grid offset mapper."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from wcwidth import wcwidth

from term_reader.text.block_detector import GridLine, is_bottom_chrome, is_rule_line

# Tool log lines (e.g. `○ Bash(...)`, `● ManageTask(...)`, `● Read(...)`, `✻ Running...`)
_TOOL_LOG_RE = re.compile(
    r"^\s*(?:"
    r"[○●◉◎✓✔✗✘⚡⚙🔧▶▸✻❅❄✳✶✽]\s+(?:"
    r"[A-Z][A-Za-z0-9_]*\(|"
    r"\[\d{2}:\d{2}:\d{2}\]|"
    r"(?:Bash|Read|Write|Edit|Search|Grep|Glob|Run|Exec|Tool|Command|Call|Task|Agent|Web|Fetch|"
    r"Running|Thinking|Working|Searching|Reading|Writing|Editing|Planning|Analyzing)\b"
    r")"
    r")",
    re.IGNORECASE,
)

# Agent internal thought block headers (agy, Claude Code, Codex verbose mode)
_THOUGHT_HEADER_RE = re.compile(
    r"^\s*[▾▸▼▶]?\s*(?:"
    r"Thought\s+for\s+\d|"
    r"Thinking(?:\s*\(\d|\s*\.\.\.|\s*:|\s+for\s+\d)|"
    r"Thought\s+process\s*:?"
    r")",
    re.IGNORECASE,
)

# Markdown structural tokens
_HEADING_PREFIX_RE = re.compile(r"^\s*(#{1,6})\s+")
_BULLET_PREFIX_RE = re.compile(
    r"^\s*(?:[-*•◦▪▸▾▼▶]|(?:\*{1,2}|_{1,2})?\d+[.)](?:\*{1,2}|_{1,2})?)\s+"
)
_BLOCKQUOTE_PREFIX_RE = re.compile(
    r"^\s*>\s*(?:\[!(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*)?"
)
_NESTED_LIST_PREFIX_RE = re.compile(
    r"^(?:[-*•◦▪▸▾▼▶]|(?:\*{1,2}|_{1,2})?\d+[.)](?:\*{1,2}|_{1,2})?)\s+"
)
_FENCE_RE = re.compile(r"^\s*```")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")

# Left-gutter sequential line numbers in terminal artifact viewers (e.g. /artifact, bat, less -N, cat -n):
# Matches: "  1 │ text", "1\ttext", "  2: text" (note: colon requires trailing space so timestamps
# like "10:15" never false-match!), "  3 | text", "  4  text", "│ 5 │ text"
_GUTTER_DELIM_RE = re.compile(
    r"^(\s*(?:[│┃║]\s*)?)(\d{1,5})(\s*[│┃║|]\s*|:\s+|\t|\s{2,})(.*)$"
)
# Matches single-space separated sequential line numbers: "1 text", "2 text", "3 text"
_GUTTER_SINGLE_SPACE_RE = re.compile(r"^(\s*)(\d{1,5})(\s)(.*)$")
# Matches standalone line-number-only lines inside a guttered block: "  4 │", "  4"
_GUTTER_EMPTY_RE = re.compile(r"^(\s*(?:[│┃║]\s*)?)(\d{1,5})\s*[│┃║|:]?\s*$")
# Matches continuation lines aligned to a box gutter without a number: "    │ more text"
_GUTTER_CONT_BOX_RE = re.compile(r"^(\s*[│┃║]\s*)(.*)$")

# Inline Markdown / paths / URLs
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_URL_RE = re.compile(r"https?://([^\s\)\]>\"']+)")
_WIN_PATH_RE = re.compile(
    r"(?:file:///)?([A-Za-z]:[\\/][^\s\)\]>\"'|*?]+)"
)
_BOLD_ITALIC_RE = re.compile(r"(\*\*\*|\*\*|__|~~|`+)")

# Diff / code heuristics for unfenced code blocks (never matches indented English prose or sub-bullets!)
_DIFF_OR_STACK_RE = re.compile(
    r"^(?:"
    r"@@\s+-\d+|diff\s+--git|---\s+[ab]/|\+\+\+\s+[ab]/|"
    r"[+-]\s{0,4}(?:def |class |import |from |return |if |for |while |const |let |var |function |public |private |#include )|"
    r"\s*(?:Traceback \(most recent call last\):|File \".+\", line \d+)"
    r")"
)
_CODE_SYNTAX_RE = re.compile(
    r"(?:"
    r"^\s*(?:def |class |import |from \S+ import |return |async def |await |const |let |var |function |public |private |protected |#include |package |using |try:|except\b|finally:|elif\b)|"
    r"[{};]\s*$|"
    r"(?:==|!=|<=|>=|=>|::|->|\+=|-=|&&|\|\|)|"
    r"[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*\([^)]*\)"
    r")"
)


def _is_unfenced_code_line(raw: str) -> bool:
    """Return True only for genuine unfenced code/diff/stacktrace lines, NOT indented bullets/prose."""
    if _DIFF_OR_STACK_RE.match(raw):
        return True
    # Nested Markdown bullets (`    - Text...`, `    * Text...`, `    1. Text...`) are PROSE, never code
    if _BULLET_PREFIX_RE.match(raw):
        return False
    # Indented line (>= 4 spaces) counts as unfenced code ONLY if it contains unmistakable code syntax
    if raw.startswith("    ") and raw.strip():
        return bool(_CODE_SYNTAX_RE.search(raw))
    return False

# Sentence splitters (avoiding common abbreviations & version numbers like v1.25 or file.py)
_ABBREV_ENDINGS = (
    "e.g.",
    "i.e.",
    "etc.",
    "vs.",
    "mr.",
    "mrs.",
    "ms.",
    "dr.",
    "prof.",
    "fig.",
    "no.",
    "vol.",
    "approx.",
)
_SENTENCE_BREAK_RE = re.compile(r"([.!?]+)(\s+|$)")


@dataclass(frozen=True)
class CharGridSpan:
    """Maps a single spoken character to its exact terminal row and display-column range."""

    row: int
    col_start: int
    col_end: int


@dataclass
class RowHighlightSpan:
    """Contiguous highlight bar on one terminal buffer row."""

    row: int
    col_start: int
    col_end: int


@dataclass
class SpokenSentence:
    """One speakable sentence with exact alignment back to terminal grid cells."""

    index: int
    spoken_text: str
    display_text: str
    char_map: list[CharGridSpan]
    is_code_summary: bool = False
    is_heading: bool = False
    source_row_start: int = 0
    source_row_end: int = 0
    anchor_row_text: str = ""
    raw_block_lines: list[str] = field(default_factory=list)

    def spans_for_char_range(self, start: int, end: int) -> list[RowHighlightSpan]:
        """Collapse char_map[start:end] into contiguous RowHighlightSpans (one per wrapped row)."""
        if not self.char_map:
            return []
        lo = max(0, min(start, len(self.char_map)))
        hi = max(lo, min(end, len(self.char_map)))
        if lo >= hi:
            return []
        by_row: dict[int, list[int]] = {}
        row_order: list[int] = []
        for span in self.char_map[lo:hi]:
            if span.row not in by_row:
                by_row[span.row] = [span.col_start, span.col_end]
                row_order.append(span.row)
            else:
                if span.col_start < by_row[span.row][0]:
                    by_row[span.row][0] = span.col_start
                if span.col_end > by_row[span.row][1]:
                    by_row[span.row][1] = span.col_end
        return [
            RowHighlightSpan(row=r, col_start=by_row[r][0], col_end=by_row[r][1])
            for r in row_order
        ]

    def full_sentence_spans(self) -> list[RowHighlightSpan]:
        return self.spans_for_char_range(0, len(self.char_map))


def compute_char_columns(line: GridLine) -> list[CharGridSpan]:
    """Precompute exact wcwidth-aware (col_start, col_end) for every character in GridLine.text."""
    spans: list[CharGridSpan] = []
    col = line.col_offset
    for ch in line.text:
        w = wcwidth(ch)
        cw = w if w > 0 else 0
        end = col + max(cw, 1)
        spans.append(CharGridSpan(row=line.row, col_start=col, col_end=end))
        col += cw
    return spans


def _display_width(text: str) -> int:
    total = 0
    for ch in text:
        w = wcwidth(ch)
        total += w if w > 0 else 0
    return total


def _is_sequential_gutter_numbers(nums: list[int], require_strict_plus_one: bool = False) -> bool:
    """Return True if extracted integers look like sequential line-number gutter labels."""
    if len(nums) < 2:
        return False
    plus_one = 0
    non_increasing = 0
    large_jumps = 0
    for a, b in zip(nums, nums[1:]):
        diff = b - a
        if diff <= 0:
            non_increasing += 1
        elif diff == 1:
            plus_one += 1
        elif diff <= 3:
            pass  # small skip (blank line omitted or wrapped line)
        else:
            large_jumps += 1
    transitions = len(nums) - 1
    if non_increasing > 0 or large_jumps > 0:
        return False
    if require_strict_plus_one:
        return plus_one >= max(2, transitions - 1)
    return plus_one >= 1


def _strip_line_number_gutters(grid_lines: Sequence[GridLine]) -> list[GridLine]:
    """Detect and strip sequential left-gutter line numbers (e.g. from Anti-Gravity /artifact views).

    Preserves exact display `col_offset` so highlight boxes still land on the actual words
    on screen (never shifted left onto the stripped line numbers).
    """
    n = len(grid_lines)
    if n < 2:
        return list(grid_lines)

    # Pass 1: try strong delimited gutter (`  1 │ text`, `1\ttext`, `  2: text`, `  3 | text`, `  4  text`)
    delim_matches: dict[int, tuple[int, int, str]] = {}  # idx -> (num, prefix_len, remainder)
    for i, gl in enumerate(grid_lines):
        if not gl.text.strip():
            continue
        m = _GUTTER_DELIM_RE.match(gl.text)
        if m:
            num = int(m.group(2))
            prefix_len = m.start(4)
            rem = m.group(4)
            delim_matches[i] = (num, prefix_len, rem)
            continue
        me = _GUTTER_EMPTY_RE.match(gl.text)
        if me:
            delim_matches[i] = (int(me.group(2)), len(gl.text), "")

    use_matches: dict[int, tuple[int, int, str]] | None = None
    if len(delim_matches) >= 2:
        ordered_idxs = sorted(delim_matches.keys())
        nums = [delim_matches[i][0] for i in ordered_idxs]
        # Strong delimiter (│ / ┃ / ║ / | / \t) vs weaker (: / 2+ spaces) + sequential numbers
        has_box_or_tab = any(
            (m := _GUTTER_DELIM_RE.match(grid_lines[i].text)) is not None
            and any(ch in m.group(3) for ch in "│┃║|\t")
            for i in ordered_idxs
            if grid_lines[i].text
        )
        min_needed = 2 if has_box_or_tab else 3
        if len(nums) >= min_needed and _is_sequential_gutter_numbers(nums):
            # Guard against accidental match on "10  apples / 11  bananas" without box/tab if only 2-3 lines
            if has_box_or_tab or nums[0] <= 2 or len(nums) >= 4 or any(
                not delim_matches[i][2].strip() for i in ordered_idxs
            ):
                use_matches = delim_matches

    # Pass 2: fallback for single-space sequential line numbers (`1 text`, `2 text`, `3 text`, ...)
    if use_matches is None and n >= 3:
        ss_matches: dict[int, tuple[int, int, str]] = {}
        for i, gl in enumerate(grid_lines):
            if not gl.text.strip():
                continue
            m = _GUTTER_SINGLE_SPACE_RE.match(gl.text)
            if m:
                rem = m.group(4)
                # Avoid real prose numbered sentences like "1. text" / "2) text" (handled by bullet stripper)
                if rem.startswith((".", ")")):
                    continue
                ss_matches[i] = (int(m.group(2)), m.start(4), rem)
                continue
            me = _GUTTER_EMPTY_RE.match(gl.text)
            if me:
                ss_matches[i] = (int(me.group(2)), len(gl.text), "")

        if len(ss_matches) >= 3:
            ordered_idxs = sorted(ss_matches.keys())
            nums = [ss_matches[i][0] for i in ordered_idxs]
            if _is_sequential_gutter_numbers(nums, require_strict_plus_one=True):
                first_num = nums[0]
                has_leading_pad = any(grid_lines[i].text.startswith(" ") for i in ordered_idxs)
                # Avoid year lists like "2024 was great\n2025 was better\n2026 is here"
                looks_like_years = all(1900 <= num <= 2100 for num in nums)
                # Strong signal: starts at 0/1, OR right-aligned padding, OR sentences wrap across numbers
                wraps_across = any(
                    not ss_matches[i][2].strip().endswith((".", "!", "?", ":"))
                    and ss_matches[i][2].strip()
                    for i in ordered_idxs[:-1]
                )
                if not looks_like_years and (
                    first_num in (0, 1) or has_leading_pad or (len(nums) >= 4 and wraps_across)
                ):
                    use_matches = ss_matches

    if not use_matches:
        return list(grid_lines)

    # Compute typical gutter width and active gutter row range so we never slice unrelated lines
    matched_indices = sorted(use_matches.keys())
    min_gutter_idx = matched_indices[0]
    max_gutter_idx = matched_indices[-1]
    gutter_widths = [
        _display_width(grid_lines[i].text[: use_matches[i][1]])
        for i in use_matches
        if use_matches[i][2]
    ]
    typical_gutter_w = min(gutter_widths) if gutter_widths else 0

    cleaned: list[GridLine] = []
    for i, gl in enumerate(grid_lines):
        if i in use_matches:
            _num, prefix_len, rem = use_matches[i]
            col_adv = _display_width(gl.text[:prefix_len])
            cleaned.append(GridLine(row=gl.row, text=rem, col_offset=gl.col_offset + col_adv))
            continue

        if min_gutter_idx <= i <= max_gutter_idx:
            # Strip matching box separator on wrapped continuation lines without a line number
            cm = _GUTTER_CONT_BOX_RE.match(gl.text)
            if cm:
                col_adv = _display_width(cm.group(1))
                cleaned.append(
                    GridLine(row=gl.row, text=cm.group(2), col_offset=gl.col_offset + col_adv)
                )
                continue

            # Preserve lines indented to align with text column (no gutter number on wrapped line)
            if typical_gutter_w > 0 and gl.text.strip():
                lead_spaces = len(gl.text) - len(gl.text.lstrip(" "))
                if lead_spaces >= typical_gutter_w:
                    cleaned.append(
                        GridLine(
                            row=gl.row,
                            text=gl.text[typical_gutter_w:],
                            col_offset=gl.col_offset + typical_gutter_w,
                        )
                    )
                    continue

        cleaned.append(gl)

    return cleaned


class _MappedTextBuilder:
    """Accumulates cleaned text while maintaining a strict 1:1 char -> CharGridSpan map."""

    def __init__(self) -> None:
        self.chars: list[str] = []
        self.spans: list[CharGridSpan] = []

    def __len__(self) -> int:
        return len(self.chars)

    def append_char(self, ch: str, span: CharGridSpan) -> None:
        self.chars.append(ch)
        self.spans.append(span)

    def append_synthetic(self, text: str, anchor: CharGridSpan) -> None:
        for ch in text:
            self.chars.append(ch)
            self.spans.append(anchor)

    def append_mapped_slice(self, text: str, col_spans: Sequence[CharGridSpan], s: int, e: int) -> None:
        for i in range(s, e):
            self.chars.append(text[i])
            self.spans.append(col_spans[i])

    def build(self) -> tuple[str, list[CharGridSpan]]:
        return "".join(self.chars), self.spans


def _span_covering(col_spans: Sequence[CharGridSpan], s: int, e: int, fallback_row: int) -> CharGridSpan:
    if not col_spans:
        return CharGridSpan(row=fallback_row, col_start=0, col_end=1)
    lo = max(0, min(s, len(col_spans) - 1))
    hi = max(lo, min(e - 1, len(col_spans) - 1))
    return CharGridSpan(
        row=col_spans[lo].row,
        col_start=col_spans[lo].col_start,
        col_end=col_spans[hi].col_end,
    )


def _append_cleaned_inline(
    builder: _MappedTextBuilder,
    line: GridLine,
    col_spans: list[CharGridSpan],
    start_idx: int,
    smart_prose: bool,
) -> None:
    """Append inline text from line.text[start_idx:], stripping Markdown and shortening paths/URLs."""
    text = line.text
    n = len(text)
    i = start_idx

    # Pre-collect non-overlapping inline replacements in [start_idx, n)
    replacements: list[tuple[int, int, str | None]] = []

    # 1. Markdown links: [label](url) -> keep label characters with exact original spans
    for m in _MD_LINK_RE.finditer(text, start_idx):
        # Replace '[' before label with empty, and '](url)' after label with empty
        replacements.append((m.start(), m.start(1), ""))
        replacements.append((m.end(1), m.end(), ""))

    if smart_prose:
        # 2. Bare URLs -> "domain link"
        for m in _URL_RE.finditer(text, start_idx):
            host = m.group(1).split("/", 1)[0].split("?", 1)[0]
            host = host.removeprefix("www.")
            replacements.append((m.start(), m.end(), f"{host} link"))

        # 3. Long Windows file paths (3+ segments) -> basename only
        for m in _WIN_PATH_RE.finditer(text, start_idx):
            full_path = m.group(1).rstrip(".,;:!?`'\"")
            seps = full_path.count("\\") + full_path.count("/")
            if seps >= 2:
                basename = Path(full_path.replace("\\", "/")).name
                if basename:
                    end_pos = m.start(1) + len(full_path)
                    replacements.append((m.start(), end_pos, basename))

    # 4. Markdown emphasis / code ticks (**, __, ~~, `) -> strip marker characters only
    for m in _BOLD_ITALIC_RE.finditer(text, start_idx):
        replacements.append((m.start(), m.end(), ""))

    # Sort and drop overlapping replacements (earlier/wider ones like links/URLs win)
    replacements.sort(key=lambda r: (r[0], -(r[1] - r[0])))
    filtered: list[tuple[int, int, str]] = []
    last_end = start_idx
    for rs, re_pos, repl in replacements:
        if rs < last_end:
            continue
        filtered.append((rs, re_pos, repl or ""))
        last_end = re_pos

    rep_idx = 0
    while i < n:
        if rep_idx < len(filtered) and i == filtered[rep_idx][0]:
            rs, re_pos, repl = filtered[rep_idx]
            rep_idx += 1
            if repl:
                anchor = _span_covering(col_spans, rs, re_pos, line.row)
                builder.append_synthetic(repl, anchor)
            i = re_pos
            continue

        ch = text[i]
        # Replace box-drawing/table pipe separators with natural pause/space
        if ch in "│┃║":
            if builder.chars and builder.chars[-1] != " ":
                builder.append_char(" ", col_spans[i])
        elif ch == "|" and smart_prose:
            if builder.chars and builder.chars[-1] not in (" ", ","):
                builder.append_synthetic(", ", col_spans[i])
        elif ch in "\t":
            if builder.chars and builder.chars[-1] != " ":
                builder.append_char(" ", col_spans[i])
        elif ch == " ":
            if builder.chars and builder.chars[-1] != " ":
                builder.append_char(" ", col_spans[i])
        else:
            builder.append_char(ch, col_spans[i])
        i += 1


def _split_mapped_sentences(
    text: str,
    spans: list[CharGridSpan],
    max_chars: int = 240,
) -> list[tuple[str, list[CharGridSpan]]]:
    """Split a cleaned paragraph into natural sentences while preserving exact char_map slices."""
    assert len(text) == len(spans)
    n = len(text)
    if n == 0:
        return []

    cut_points: list[int] = [0]
    for m in _SENTENCE_BREAK_RE.finditer(text):
        end_punct = m.end(1)
        next_start = m.end()
        # Avoid breaking on abbreviations (e.g., i.e., Dr., etc.) — require whole-word match
        # so words like "teams." or "items." do NOT match "ms."!
        word_start = end_punct
        while word_start > 0 and text[word_start - 1] not in " \t\n([\"'":
            word_start -= 1
        last_token = text[word_start:end_punct].lower()
        if last_token in _ABBREV_ENDINGS:
            continue
        # Avoid breaking on decimals / versions / filenames (e.g. "1.15" or "app.py" where no space follows)
        if m.group(2) == "" and end_punct < n:
            continue
        # Avoid breaking on numbered list prefix like "1." right at start
        if end_punct - cut_points[-1] <= 3 and text[cut_points[-1] : end_punct].strip().rstrip(".").isdigit():
            continue
        cut_points.append(next_start)

    if cut_points[-1] < n:
        cut_points.append(n)

    raw_chunks: list[tuple[int, int]] = []
    for k in range(len(cut_points) - 1):
        s, e = cut_points[k], cut_points[k + 1]
        # Sub-split very long run-on sentences at comma/semicolon/colon or space near max_chars
        while e - s > max_chars:
            split_at = -1
            for sep in ("; ", ": ", ", ", " — ", " - ", " "):
                pos = text.rfind(sep, s + int(max_chars * 0.5), s + max_chars)
                if pos != -1:
                    split_at = pos + len(sep)
                    break
            if split_at == -1:
                split_at = s + max_chars
            raw_chunks.append((s, split_at))
            s = split_at
        raw_chunks.append((s, e))

    result: list[tuple[str, list[CharGridSpan]]] = []
    for s, e in raw_chunks:
        while s < e and text[s].isspace():
            s += 1
        while e > s and text[e - 1].isspace():
            e -= 1
        if s < e:
            chunk_text = text[s:e]
            # Skip chunks containing only punctuation/symbols with no letters/digits
            if re.search(r"[A-Za-z0-9]", chunk_text):
                result.append((chunk_text, spans[s:e]))
    return result


def clean_grid_lines(
    grid_lines: Sequence[GridLine],
    smart_prose: bool = True,
    code_block_min_lines: int = 5,
    start_index: int = 0,
    skip_thoughts: bool = True,
    thought_rows: frozenset[int] = frozenset(),
) -> list[SpokenSentence]:
    """Transform terminal GridLines into aligned SpokenSentences.

    In Smart Prose mode:
      - Strips ASCII rules, Markdown markers, and noisy tool badges
      - Unwraps terminal hard-wraps within paragraphs while preserving exact per-char grid coords
      - Replaces long fenced/indented code blocks with a brief spoken cue
      - Shortens verbose file paths and URLs
    """
    # Strip sequential left-gutter line numbers (e.g. Anti-Gravity /artifact viewer) in Smart Prose mode
    if smart_prose:
        grid_lines = _strip_line_number_gutters(grid_lines)

    sentences: list[SpokenSentence] = []
    idx_counter = start_index
    n = len(grid_lines)
    i = 0

    def _emit_paragraph(
        para_lines: list[GridLine],
        is_heading: bool = False,
        strip_prefix_on_first: int = 0,
    ) -> None:
        nonlocal idx_counter
        if not para_lines:
            return
        builder = _MappedTextBuilder()
        for p_idx, gl in enumerate(para_lines):
            col_spans = compute_char_columns(gl)
            if not col_spans:
                continue
            start_ch = strip_prefix_on_first if p_idx == 0 else 0
            # Trim leading indentation on continuation wrapped lines
            if p_idx > 0:
                while start_ch < len(gl.text) and gl.text[start_ch] == " ":
                    start_ch += 1
            if start_ch >= len(gl.text):
                continue
            if len(builder) > 0 and builder.chars[-1] != " ":
                # Handle hyphenated word wrap cleanly; otherwise join with a space
                builder.append_synthetic(" ", col_spans[start_ch])
            _append_cleaned_inline(builder, gl, col_spans, start_ch, smart_prose=smart_prose)

        full_text, full_spans = builder.build()
        if not full_text.strip():
            return
        chunks = _split_mapped_sentences(full_text, full_spans)
        raw_lines = [gl.text for gl in para_lines]
        row_to_raw = {gl.row: gl.text for gl in para_lines}
        for chunk_text, chunk_spans in chunks:
            row_start = min(sp.row for sp in chunk_spans)
            row_end = max(sp.row for sp in chunk_spans)
            sentences.append(
                SpokenSentence(
                    index=idx_counter,
                    spoken_text=chunk_text,
                    display_text=chunk_text,
                    char_map=chunk_spans,
                    is_code_summary=False,
                    is_heading=is_heading,
                    source_row_start=row_start,
                    source_row_end=row_end,
                    anchor_row_text=row_to_raw.get(row_start, ""),
                    raw_block_lines=raw_lines,
                )
            )
            idx_counter += 1

    while i < n:
        gl = grid_lines[i]
        stripped = gl.text.strip()

        # Skip blank lines, ASCII rules, Markdown table separator lines, and TUI chrome
        if (
            not stripped
            or is_rule_line(stripped)
            or _TABLE_SEP_RE.match(stripped)
            or (smart_prose and is_bottom_chrome(stripped))
        ):
            i += 1
            continue

        # Skip UIA color-verified verbose agent thought rows with 100% precision
        if smart_prose and skip_thoughts and gl.row in thought_rows:
            i += 1
            continue

        # Skip agent internal thought blocks (`▾ Thought for 8s` / `▾ Thinking  (16s)`) in Smart Prose mode
        if smart_prose and skip_thoughts and _THOUGHT_HEADER_RE.match(gl.text):
            i += 1
            # Rule A: In high-verbosity CLI agents (agy/claude/codex), a multi-paragraph
            # thought block before a tool call runs all the way to that tool call (`● ...`)
            # or to another thought header. Look ahead while lines remain indented/blank.
            look = i
            tool_after_thoughts = -1
            while look < n:
                lt = grid_lines[look].text
                ls = lt.strip()
                if not ls:
                    look += 1
                    continue
                if _TOOL_LOG_RE.match(lt) or _THOUGHT_HEADER_RE.match(lt):
                    tool_after_thoughts = look
                    break
                if is_rule_line(ls) or _HEADING_PREFIX_RE.match(lt) or not lt.startswith("  "):
                    break
                look += 1

            if tool_after_thoughts != -1:
                i = tool_after_thoughts
                continue

            # Rule B: Final thought block immediately preceding the assistant's final reply
            # (no tool call after it) — skip the contiguous thought paragraph up to the blank line.
            while i < n:
                nxt_txt = grid_lines[i].text
                nxt_strip = nxt_txt.strip()
                if not nxt_strip:
                    i += 1
                    break
                if (
                    is_rule_line(nxt_strip)
                    or _TOOL_LOG_RE.match(nxt_txt)
                    or _THOUGHT_HEADER_RE.match(nxt_txt)
                    or _HEADING_PREFIX_RE.match(nxt_txt)
                ):
                    break
                i += 1
            continue

        # Skip compact CLI tool execution log lines (and wrapped continuations) in Smart Prose mode
        if smart_prose and _TOOL_LOG_RE.match(gl.text):
            i += 1
            # Consume wrapped continuation lines of a long tool call like `● Bash(...)`
            while i < n:
                nxt_txt = grid_lines[i].text
                nxt_strip = nxt_txt.strip()
                if not nxt_strip or is_rule_line(nxt_strip):
                    break
                if (
                    _TOOL_LOG_RE.match(nxt_txt)
                    or _THOUGHT_HEADER_RE.match(nxt_txt)
                    or _HEADING_PREFIX_RE.match(nxt_txt)
                    or _BULLET_PREFIX_RE.match(nxt_txt)
                    or _FENCE_RE.match(nxt_txt)
                ):
                    break
                # Tool continuations either have deep indent or end with `(ctrl+o to expand)`
                if "(ctrl+o to expand)" in nxt_strip or nxt_txt.startswith("    "):
                    i += 1
                    continue
                break
            continue

        # Fenced code block (``` ... ```)
        if _FENCE_RE.match(gl.text):
            fence_start = i
            lang = stripped.lstrip("`").strip().split()[0] if stripped.lstrip("`").strip() else ""
            i += 1
            code_lines: list[GridLine] = []
            while i < n and not _FENCE_RE.match(grid_lines[i].text):
                code_lines.append(grid_lines[i])
                i += 1
            if i < n and _FENCE_RE.match(grid_lines[i].text):
                i += 1  # consume closing fence

            non_empty_code = [cl for cl in code_lines if cl.text.strip()]
            if smart_prose and len(non_empty_code) >= code_block_min_lines:
                anchor_line = non_empty_code[0] if non_empty_code else grid_lines[fence_start]
                col_spans = compute_char_columns(anchor_line)
                anchor = _span_covering(col_spans, 0, len(anchor_line.text), anchor_line.row)
                lang_label = f"{lang} " if lang and lang.isalnum() else ""
                cue = f"{lang_label.capitalize()}code block, {len(non_empty_code)} lines, skipped."
                if not lang_label:
                    cue = f"Code block, {len(non_empty_code)} lines, skipped."
                sentences.append(
                    SpokenSentence(
                        index=idx_counter,
                        spoken_text=cue,
                        display_text=cue,
                        char_map=[anchor] * len(cue),
                        is_code_summary=True,
                        source_row_start=grid_lines[fence_start].row,
                        source_row_end=(code_lines[-1].row if code_lines else grid_lines[fence_start].row),
                        raw_block_lines=[cl.text for cl in code_lines],
                    )
                )
                idx_counter += 1
            elif non_empty_code:
                # Short code block or Read All mode -> read line by line
                for cl in non_empty_code:
                    _emit_paragraph([cl], is_heading=False)
            continue

        # Unfenced contiguous diff / code block in Smart Prose mode
        if smart_prose and _is_unfenced_code_line(gl.text):
            run_start = i
            run: list[GridLine] = []
            while i < n:
                cur = grid_lines[i]
                if not cur.text.strip():
                    # Allow single blank line inside a code run if followed by more code
                    if i + 1 < n and _is_unfenced_code_line(grid_lines[i + 1].text):
                        run.append(cur)
                        i += 1
                        continue
                    break
                if _is_unfenced_code_line(cur.text):
                    run.append(cur)
                    i += 1
                else:
                    break
            non_empty_run = [r for r in run if r.text.strip()]
            if len(non_empty_run) >= code_block_min_lines:
                anchor_line = non_empty_run[0]
                col_spans = compute_char_columns(anchor_line)
                anchor = _span_covering(col_spans, 0, len(anchor_line.text), anchor_line.row)
                cue = f"Code snippet, {len(non_empty_run)} lines, skipped."
                sentences.append(
                    SpokenSentence(
                        index=idx_counter,
                        spoken_text=cue,
                        display_text=cue,
                        char_map=[anchor] * len(cue),
                        is_code_summary=True,
                        source_row_start=non_empty_run[0].row,
                        source_row_end=non_empty_run[-1].row,
                        raw_block_lines=[r.text for r in non_empty_run],
                    )
                )
                idx_counter += 1
                continue
            else:
                # Too short to skip — rewind and process as normal prose
                i = run_start

        # Heading line (# Heading)
        hm = _HEADING_PREFIX_RE.match(gl.text)
        if hm:
            _emit_paragraph([gl], is_heading=True, strip_prefix_on_first=hm.end())
            i += 1
            continue

        # Bullet / numbered list item (plus indented continuation lines)
        bm = _BULLET_PREFIX_RE.match(gl.text)
        if bm:
            para = [gl]
            prefix_len = bm.end() if smart_prose else 0
            i += 1
            while i < n:
                nxt = grid_lines[i]
                ns = nxt.text.strip()
                if (
                    not ns
                    or is_rule_line(ns)
                    or _FENCE_RE.match(nxt.text)
                    or _HEADING_PREFIX_RE.match(nxt.text)
                    or _BULLET_PREFIX_RE.match(nxt.text)
                    or _TABLE_SEP_RE.match(ns)
                    or (smart_prose and _TOOL_LOG_RE.match(nxt.text))
                    or (smart_prose and is_bottom_chrome(ns))
                    or (smart_prose and skip_thoughts and (nxt.row in thought_rows or _THOUGHT_HEADER_RE.match(nxt.text)))
                ):
                    break
                para.append(nxt)
                i += 1
            _emit_paragraph(para, is_heading=False, strip_prefix_on_first=prefix_len)
            continue

        # Blockquote line (> ...) — also strip nested list markers like `> 1. Point` in Smart Prose
        qm = _BLOCKQUOTE_PREFIX_RE.match(gl.text)
        if qm:
            strip_len = qm.end()
            if smart_prose:
                nlm = _NESTED_LIST_PREFIX_RE.match(gl.text[strip_len:])
                if nlm:
                    strip_len += nlm.end()
            _emit_paragraph([gl], is_heading=False, strip_prefix_on_first=strip_len)
            i += 1
            continue

        # Normal paragraph — unwrap consecutive prose lines into one paragraph
        para = [gl]
        i += 1
        while i < n:
            nxt = grid_lines[i]
            ns = nxt.text.strip()
            if (
                not ns
                or is_rule_line(ns)
                or _FENCE_RE.match(nxt.text)
                or _HEADING_PREFIX_RE.match(nxt.text)
                or _BULLET_PREFIX_RE.match(nxt.text)
                or _BLOCKQUOTE_PREFIX_RE.match(nxt.text)
                or _TABLE_SEP_RE.match(ns)
                or (smart_prose and _TOOL_LOG_RE.match(nxt.text))
                or (smart_prose and is_bottom_chrome(ns))
                or (smart_prose and skip_thoughts and (nxt.row in thought_rows or _THOUGHT_HEADER_RE.match(nxt.text)))
            ):
                break
            para.append(nxt)
            i += 1
        _emit_paragraph(para, is_heading=False)

    return sentences


def clean_markdown_text(
    markdown_text: str,
    smart_prose: bool = True,
    code_block_min_lines: int = 5,
) -> list[SpokenSentence]:
    """Clean a raw Markdown document (e.g. an artifact .md file) into SpokenSentences."""
    lines = markdown_text.splitlines()
    grid_lines = [GridLine(row=idx, text=line.rstrip()) for idx, line in enumerate(lines)]
    return clean_grid_lines(
        grid_lines,
        smart_prose=smart_prose,
        code_block_min_lines=code_block_min_lines,
    )


def align_word_tokens(
    spoken_text: str,
    raw_words: Sequence[tuple[str, int, int]],
) -> list[tuple[str, int, int, int, int]]:
    """Sequentially align (word_text, start_ms, end_ms) tokens to char ranges in spoken_text.

    Returns list of (word_text, start_ms, end_ms, char_start, char_end).
    Handles punctuation differences, contractions, and case differences gracefully without drift.
    """
    if not spoken_text or not raw_words:
        return []

    lower_src = spoken_text.lower()
    src_len = len(spoken_text)
    cursor = 0
    aligned: list[tuple[str, int, int, int, int]] = []

    for w_text, start_ms, end_ms in raw_words:
        needle = w_text.strip()
        if not needle:
            continue
        needle_low = needle.lower()

        # Exact forward match within a reasonable lookahead window
        pos = lower_src.find(needle_low, cursor, min(src_len, cursor + 80))
        if pos != -1:
            end_pos = pos + len(needle_low)
            aligned.append((needle, start_ms, end_ms, pos, end_pos))
            cursor = end_pos
            continue

        # Fallback 1: strip punctuation from needle and search
        alnum = re.sub(r"[^a-z0-9]", "", needle_low)
        if alnum:
            pos = lower_src.find(alnum, cursor, min(src_len, cursor + 80))
            if pos != -1:
                end_pos = pos + len(alnum)
                aligned.append((needle, start_ms, end_ms, pos, end_pos))
                cursor = end_pos
                continue

        # Fallback 2: advance to next word token in spoken_text so highlighting never stalls
        m = re.search(r"\S+", spoken_text[cursor:])
        if m:
            pos = cursor + m.start()
            end_pos = cursor + m.end()
            aligned.append((needle, start_ms, end_ms, pos, end_pos))
            cursor = end_pos
        else:
            aligned.append((needle, start_ms, end_ms, max(0, src_len - 1), src_len))

    return aligned
