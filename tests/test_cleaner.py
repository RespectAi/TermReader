"""Unit tests for Smart Prose cleaning, grid offset mapping, word alignment, and live tailing."""

from __future__ import annotations

from term_reader.text.block_detector import GridLine
from term_reader.text.cleaner import (
    align_word_tokens,
    clean_grid_lines,
    clean_markdown_text,
)
from term_reader.text.live_tailer import LiveTailState
from term_reader.uia.terminal_bridge import TerminalSnapshot


def test_smart_prose_strips_markdown_and_preserves_exact_grid_columns() -> None:
    # 'The **quick** brown fox' -> 'quick' starts at col 6 and ends at col 11!
    line = GridLine(row=10, text="The **quick** brown fox jumps.")
    sents = clean_grid_lines([line], smart_prose=True)
    assert len(sents) == 1
    s = sents[0]
    assert s.spoken_text == "The quick brown fox jumps."
    assert len(s.char_map) == len(s.spoken_text)

    # Locate 'quick' inside spoken_text and verify its char_map points back to cols 6..11
    q_idx = s.spoken_text.index("quick")
    spans = s.spans_for_char_range(q_idx, q_idx + 5)
    assert len(spans) == 1
    assert spans[0].row == 10
    assert spans[0].col_start == 6
    assert spans[0].col_end == 11


def test_wrapped_lines_unwrap_and_produce_multi_row_sentence_spans() -> None:
    lines = [
        GridLine(row=20, text="This is a long explanation that wraps cleanly"),
        GridLine(row=21, text="across two terminal rows without pausing."),
    ]
    sents = clean_grid_lines(lines, smart_prose=True)
    assert len(sents) == 1
    s = sents[0]
    assert s.spoken_text == (
        "This is a long explanation that wraps cleanly across two terminal rows without pausing."
    )
    full_spans = s.full_sentence_spans()
    assert [sp.row for sp in full_spans] == [20, 21]
    assert full_spans[0].col_start == 0
    assert full_spans[1].col_start == 0


def test_smart_prose_skips_long_code_block_while_read_all_keeps_it() -> None:
    lines = [
        GridLine(row=0, text="Here is the helper function:"),
        GridLine(row=1, text="```python"),
        GridLine(row=2, text="def add(a, b):"),
        GridLine(row=3, text="    x = a + b"),
        GridLine(row=4, text="    y = x * 2"),
        GridLine(row=5, text="    z = y - 1"),
        GridLine(row=6, text="    return z"),
        GridLine(row=7, text="```"),
        GridLine(row=8, text="That concludes the implementation."),
    ]
    prose = clean_grid_lines(lines, smart_prose=True, code_block_min_lines=5)
    assert len(prose) == 3
    assert prose[1].is_code_summary is True
    assert "5 lines, skipped" in prose[1].spoken_text
    assert len(prose[1].char_map) == len(prose[1].spoken_text)

    read_all = clean_grid_lines(lines, smart_prose=False, code_block_min_lines=5)
    assert all(not s.is_code_summary for s in read_all)
    assert any("def add" in s.spoken_text for s in read_all)


def test_path_and_url_shortening_in_smart_prose() -> None:
    lines = [
        GridLine(
            row=5,
            text=r"Updated C:\Users\Moses\term-reader\src\app.py and docs at https://github.com/org/repo/issues/1.",
        )
    ]
    sents = clean_grid_lines(lines, smart_prose=True)
    assert len(sents) == 1
    assert "app.py" in sents[0].spoken_text
    assert "C:\\Users\\Moses" not in sents[0].spoken_text
    assert "github.com link" in sents[0].spoken_text
    assert len(sents[0].char_map) == len(sents[0].spoken_text)


def test_word_token_alignment_handles_punctuation_and_contractions() -> None:
    spoken = "Don't skip v1.25 — it's fast, accurate, and reliable!"
    raw = [
        ("Don't", 0, 220),
        ("skip", 220, 440),
        ("v1.25", 440, 800),
        ("it's", 850, 1020),
        ("fast", 1020, 1280),
        ("accurate", 1320, 1700),
        ("and", 1700, 1850),
        ("reliable", 1850, 2300),
    ]
    aligned = align_word_tokens(spoken, raw)
    assert len(aligned) == len(raw)
    for word_text, _s, _e, c0, c1 in aligned:
        assert spoken[c0:c1].lower().startswith(word_text[:3].lower())


def test_markdown_artifact_cleaning_marks_headings() -> None:
    md = "# Overview\n\nThis plan explains **TermReader** cleanly.\n\n## Details\nSecond section."
    sents = clean_markdown_text(md, smart_prose=True)
    assert len(sents) >= 4
    assert sents[0].is_heading is True
    assert sents[0].spoken_text == "Overview"
    assert sents[1].is_heading is False


def test_live_tailer_commits_newly_stabilized_streaming_lines() -> None:
    tailer = LiveTailState(committed_end_row=2)

    def _snap(lines: list[str]) -> TerminalSnapshot:
        return TerminalSnapshot(
            hwnd=1,
            pane_rect=(0, 0, 900, 500),
            row_rects=[(0, i * 19.0, 900, 19.0) for i in range(10)],
            lines=lines,
            cols=100,
            scroll_val=0,
            scroll_min=0,
            scroll_max=0,
            selection_text=None,
            selection_rects=[],
            timestamp=0.0,
        )

    # Half-typed line without punctuation shouldn't commit immediately on poll 1
    d1 = tailer.poll_delta(_snap(["l0", "l1", "l2", "Still streaming this"]))
    assert d1 == []

    # Once a new line starts below it, row 3 commits immediately
    d2 = tailer.poll_delta(_snap(["l0", "l1", "l2", "Still streaming this line", "And now another."]))
    assert [g.row for g in d2] == [3, 4]
    assert tailer.committed_end_row == 4


def test_smart_prose_skips_agent_thought_blocks_and_tool_badges() -> None:
    lines = [
        GridLine(row=10, text="● ManageTask(status task-180) (ctrl+o to expand)"),
        GridLine(row=11, text=""),
        GridLine(row=12, text="▾ Thought for 8s, 188 tokens"),
        GridLine(row=13, text="  Internal reasoning paragraph that should not be read aloud"),
        GridLine(row=14, text="  when skip_thoughts is enabled."),
        GridLine(row=15, text=""),
        GridLine(row=16, text="  TermReader is now running live! Look at the top-right corner."),
    ]
    sents = clean_grid_lines(lines, smart_prose=True, skip_thoughts=True)
    assert len(sents) == 2
    assert sents[0].spoken_text == "TermReader is now running live!"
    assert sents[1].spoken_text == "Look at the top-right corner."

    # Read All mode keeps thoughts & tools when requested
    all_sents = clean_grid_lines(lines, smart_prose=False, skip_thoughts=True)
    assert any("Internal reasoning" in s.spoken_text for s in all_sents)


def test_smart_prose_skips_multiparagraph_thinking_block_before_tool_call() -> None:
    lines = [
        GridLine(row=1, text="▾ Thinking  (16s)"),
        GridLine(row=2, text="  First paragraph of verbose internal thoughts."),
        GridLine(row=3, text=""),
        GridLine(row=4, text="  Second paragraph of internal thoughts across a blank line."),
        GridLine(row=5, text=""),
        GridLine(row=6, text="● Bash(pytest -v) (ctrl+o to expand)"),
        GridLine(row=7, text=""),
        GridLine(row=8, text="  All tests passed cleanly and the fix is ready."),
    ]
    sents = clean_grid_lines(lines, smart_prose=True, skip_thoughts=True)
    assert len(sents) == 1
    assert sents[0].spoken_text == "All tests passed cleanly and the fix is ready."
    assert sents[0].source_row_start == 8


def test_smart_prose_skips_uia_color_verified_thought_rows() -> None:
    lines = [
        GridLine(row=100, text="▾ Thought for 15s, 1.2k tokens"),
        GridLine(row=101, text="  Paragraph one of internal thoughts."),
        GridLine(row=102, text=""),
        GridLine(row=103, text="  Paragraph two of internal thoughts."),
        GridLine(row=104, text=""),
        GridLine(row=105, text="  Actual final assistant answer starts here."),
    ]
    sents = clean_grid_lines(
        lines,
        smart_prose=True,
        skip_thoughts=True,
        thought_rows=frozenset({100, 101, 103}),
    )
    assert len(sents) == 1
    assert sents[0].spoken_text == "Actual final assistant answer starts here."
    assert sents[0].source_row_start == 105


def test_smart_prose_does_not_skip_indented_subbullets_as_code_snippet() -> None:
    lines = [
        GridLine(row=0, text="  3. Better Offline Fallback Voices:"),
        GridLine(row=1, text="     - TermReader now prefers Windows 11 OneCore voices"),
        GridLine(row=2, text="       over the older robotic SAPI5 Desktop voices."),
        GridLine(row=3, text="     - Yes, Microsoft also offers free offline Windows 11"),
        GridLine(row=4, text="       Natural Voices that run locally with tiny RAM."),
        GridLine(row=5, text="       Open Settings and add Ryan or Aria anytime."),
    ]
    sents = clean_grid_lines(lines, smart_prose=True, code_block_min_lines=5)
    assert all(not s.is_code_summary for s in sents)
    joined = " ".join(s.spoken_text for s in sents)
    assert "Windows 11 OneCore voices" in joined
    assert "free offline Windows 11 Natural Voices" in joined


def test_live_tailer_never_reads_multiline_user_draft_in_input_box() -> None:
    tailer = LiveTailState(committed_end_row=2)
    lines = [
        "  Agent reply line one.",
        "  Agent reply line two.",
        "  Agent reply final line.",
        "────────────────────────────────────────────────────────────",
        "> I am typing a long multi-line reply in the chat box",
        "  line two of my draft",
        "  line three of my draft",
        "  line four of my draft",
        "  line five of my draft",
        "  line six of my draft",
        "  line seven of my draft.",
        "────────────────────────────────────────────────────────────",
        "C:\\Users\\Moses                Gemini Neon · xhigh · ▄ 42%",
    ]
    snap = TerminalSnapshot(
        hwnd=1,
        pane_rect=(0, 0, 900, 500),
        row_rects=[(0, i * 19.0, 900, 19.0) for i in range(len(lines))],
        lines=lines,
        cols=100,
        scroll_val=0,
        scroll_min=0,
        scroll_max=0,
        selection_text=None,
        selection_rects=[],
        timestamp=0.0,
    )
    delta = tailer.poll_delta(snap)
    assert delta == []
    # Even if the closing rule wasn't rendered yet, tailer seals before `────` + `>`
    lines_no_bottom_rule = lines[:-2]
    snap2 = TerminalSnapshot(
        hwnd=1,
        pane_rect=(0, 0, 900, 500),
        row_rects=[(0, i * 19.0, 900, 19.0) for i in range(len(lines_no_bottom_rule))],
        lines=lines_no_bottom_rule,
        cols=100,
        scroll_val=0,
        scroll_min=0,
        scroll_max=0,
        selection_text=None,
        selection_rects=[],
        timestamp=0.0,
    )
    delta2 = tailer.poll_delta(snap2)
    assert delta2 == []
    assert tailer.sealed is True


def test_anchor_row_text_tracks_each_sentences_own_row() -> None:
    lines = [
        GridLine(row=50, text="First sentence sits on row fifty."),
        GridLine(row=51, text="Second sentence sits on row fifty one."),
        GridLine(row=52, text="Third sentence sits on row fifty two."),
    ]
    sents = clean_grid_lines(lines, smart_prose=True)
    assert len(sents) == 3
    assert sents[0].source_row_start == 50
    assert "row fifty." in sents[0].anchor_row_text
    assert sents[1].source_row_start == 51
    assert "fifty one" in sents[1].anchor_row_text
    assert sents[2].source_row_start == 52
    assert "fifty two" in sents[2].anchor_row_text


def test_strip_box_line_number_gutter_preserves_col_offset_and_skips_blank_numbers() -> None:
    lines = [
        GridLine(row=0, text="  1 │ # Implementation Plan"),
        GridLine(row=1, text="  2 │"),
        GridLine(row=2, text="  3 │ This sentence wraps smoothly across"),
        GridLine(row=3, text="  4 │ two numbered artifact lines."),
        GridLine(row=4, text="  5 │   1. First bullet inside artifact."),
        GridLine(row=5, text="  6 │   **2.** Bolded bullet inside artifact."),
    ]
    sents = clean_grid_lines(lines, smart_prose=True)
    spoken = [s.spoken_text for s in sents]
    assert spoken == [
        "Implementation Plan",
        "This sentence wraps smoothly across two numbered artifact lines.",
        "First bullet inside artifact.",
        "Bolded bullet inside artifact.",
    ]
    # Verify exact column offset: "This" starts at col 6 (after "  3 │ "), NOT col 0!
    spans = sents[1].spans_for_char_range(0, 4)
    assert spans[0].row == 2
    assert spans[0].col_start == len("  3 │ ")
    assert spans[0].col_end == len("  3 │ ") + 4


def test_strip_single_space_and_space_padded_artifact_line_numbers() -> None:
    lines = [
        GridLine(row=10, text="1 Overview of the design"),
        GridLine(row=11, text="2 that explains every single step"),
        GridLine(row=12, text="3 without reading line numbers."),
        GridLine(row=13, text="4"),
        GridLine(row=14, text="5 Next block starts cleanly here."),
    ]
    sents = clean_grid_lines(lines, smart_prose=True)
    spoken = [s.spoken_text for s in sents]
    assert spoken == [
        "Overview of the design that explains every single step without reading line numbers.",
        "Next block starts cleanly here.",
    ]
    # Check "Overview" maps to col 2 (after "1 "), NOT col 0!
    spans = sents[0].spans_for_char_range(0, 8)
    assert spans[0].col_start == 2
    assert spans[0].col_end == 10


def test_does_not_strip_real_year_sentences_or_plain_numbers() -> None:
    lines = [
        GridLine(row=0, text="2024 was a busy year for launches."),
        GridLine(row=1, text="2025 improved reliability across teams."),
        GridLine(row=2, text="2026 brings even faster releases."),
    ]
    sents = clean_grid_lines(lines, smart_prose=True)
    assert sents[0].spoken_text.startswith("2024 was a busy year")
    assert sents[1].spoken_text.startswith("2025 improved reliability")
    assert sents[2].spoken_text.startswith("2026 brings even faster")


def test_does_not_strip_clock_timestamps_as_line_numbers() -> None:
    lines = [
        GridLine(row=0, text="10:15 Standup meeting."),
        GridLine(row=1, text="11:30 Design review."),
        GridLine(row=2, text="12:00 Lunch break."),
    ]
    sents = clean_grid_lines(lines, smart_prose=True)
    joined = " ".join(s.spoken_text for s in sents)
    assert "10:15" in joined
    assert "11:30" in joined
    assert "12:00" in joined


def test_strip_blockquote_nested_numbered_list_in_smart_prose() -> None:
    lines = [
        GridLine(row=0, text="> 1. First quoted point."),
        GridLine(row=1, text="> 2. Second quoted point."),
    ]
    sents = clean_grid_lines(lines, smart_prose=True)
    assert [s.spoken_text for s in sents] == [
        "First quoted point.",
        "Second quoted point.",
    ]


def test_artifact_reader_mode_strips_line_numbers_in_markdown_text() -> None:
    md = (
        "  1  # Goal\n"
        "  2  \n"
        "  3  Here is a clean sentence inside\n"
        "  4  a numbered artifact view.\n"
    )
    sents = clean_markdown_text(md, smart_prose=True)
    assert [s.spoken_text for s in sents] == [
        "Goal",
        "Here is a clean sentence inside a numbered artifact view.",
    ]


