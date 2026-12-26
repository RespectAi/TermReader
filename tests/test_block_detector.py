"""Unit tests for universal terminal response detection, chrome stripping, and artifact extraction."""

from __future__ import annotations

from pathlib import Path

from term_reader.text.block_detector import (
    detect_block,
    extract_artifact_paths,
    strip_bottom_chrome_index,
)
from term_reader.uia.terminal_bridge import TerminalSnapshot


def _make_snapshot(
    lines: list[str],
    scroll_val: int = 0,
    selection_text: str | None = None,
) -> TerminalSnapshot:
    vis = min(25, max(1, len(lines)))
    row_rects = [(100.0, 50.0 + i * 19.0, 900.0, 19.0) for i in range(vis)]
    return TerminalSnapshot(
        hwnd=12345,
        pane_rect=(92.0, 42.0, 932.0, 491.0),
        row_rects=row_rects,
        lines=lines,
        cols=100,
        scroll_val=scroll_val,
        scroll_min=0,
        scroll_max=max(0, len(lines) - vis),
        selection_text=selection_text,
        selection_rects=[],
        timestamp=0.0,
    )


def test_strip_bottom_chrome_handles_agy_input_box() -> None:
    lines = [
        "> Explain how UIA scrolling works",
        "",
        "Windows Terminal exposes RangeValuePattern on its Vertical ScrollBar.",
        "Each unit corresponds to exactly one buffer line.",
        "○ Bash(Get-Process WindowsTerminal) (ctrl+o to expand)",
        "❅ Running command...",
        "────────────────────────────────────────────────────────────────────",
        "> [Pasted text #1 +14 lines]",
        "────────────────────────────────────────────────────────────────────",
        "esc to cancel                               Gemini Neon · xhigh · ▄ 47%",
    ]
    end = strip_bottom_chrome_index(lines)
    assert lines[end] == "Each unit corresponds to exactly one buffer line."


def test_detect_latest_reply_from_agent_prompt() -> None:
    lines = [
        "PS C:\\Users\\Moses> agy",
        "",
        "> First question",
        "Old answer from earlier turn.",
        "",
        "> Second question about architecture",
        "",
        "Here is the new detailed answer.",
        "It spans multiple lines cleanly.",
        "──────────────────────────────────────────────────",
        "> ",
        "──────────────────────────────────────────────────",
        "esc to cancel                          Gemini Neon · 47%",
    ]
    snap = _make_snapshot(lines)
    block = detect_block(snap, mode="auto", verify_artifact_paths=False)
    assert block is not None
    assert block.source == "latest_reply"
    texts = [gl.text for gl in block.lines]
    assert texts == [
        "Here is the new detailed answer.",
        "It spans multiple lines cleanly.",
    ]
    assert block.start_row == 7
    assert block.end_row == 8


def test_detect_does_not_confuse_github_alert_blockquote_with_prompt() -> None:
    lines = [
        "PS C:\\Users\\Moses> codex",
        "",
        "> Review the security setup",
        "",
        "Everything looks solid overall.",
        "",
        "> [!IMPORTANT]",
        "> Make sure TLS verification stays enabled.",
        "",
        "Summary complete.",
    ]
    snap = _make_snapshot(lines)
    block = detect_block(snap, mode="auto", verify_artifact_paths=False)
    assert block is not None
    joined = "\n".join(gl.text for gl in block.lines)
    assert "Everything looks solid overall." in joined
    assert "Make sure TLS verification stays enabled." in joined
    assert "Summary complete." in joined


def test_selection_takes_priority_with_exact_column_offset() -> None:
    lines = [
        "Line zero header",
        "Here is an important sentence to read aloud right now.",
        "Line two footer",
    ]
    snap = _make_snapshot(lines, selection_text="important sentence to read")
    block = detect_block(snap, mode="auto", verify_artifact_paths=False)
    assert block is not None
    assert block.source == "selection"
    assert len(block.lines) == 1
    assert block.lines[0].row == 1
    assert block.lines[0].col_offset == len("Here is an ")
    assert block.lines[0].text == "important sentence to read"


def test_extract_artifact_paths(tmp_path: Path) -> None:
    md_file = tmp_path / "implementation_plan.md"
    md_file.write_text("# Plan\nHello world.", encoding="utf-8")
    lines = [
        f"See [implementation_plan.md](file:///{str(md_file).replace(chr(92), '/')}) for details.",
        f"Also saved at {md_file}.",
    ]
    found = extract_artifact_paths(lines, verify_exists=True)
    assert len(found) == 1
    assert Path(found[0]).resolve() == md_file.resolve()


def test_detect_skips_multiline_wrapped_user_prompt_and_task_footer() -> None:
    lines = [
        "────────────────────────────────────────────────────────────",
        "> First line of a very long user question that wraps onto",
        "  second line of the user query and even a",
        "  third continuation line.",
        "",
        "  Here is the actual assistant response paragraph.",
        "  It should start directly here.",
        "● [21:48:56] Set-Location C:\\Users\\Moses ... running",
        "────────────────────────────────────────────────────────────",
        "esc to cancel                         Gemini Neon · 44%",
    ]
    snap = _make_snapshot(lines)
    block = detect_block(snap, mode="auto", verify_artifact_paths=False)
    assert block is not None
    texts = [gl.text.strip() for gl in block.lines]
    assert texts == [
        "Here is the actual assistant response paragraph.",
        "It should start directly here.",
    ]


def test_detect_codex_alternate_screen_strips_placeholder_and_model_footer() -> None:
    lines = [
        "› i mean update codex on this machine",
        "  installed separately, so that would create a different install.",
        "",
        "  Worked for 8m 53s • 21:58",
        "",
        "› so you cant update this one ?",
        "",
        "• I can keep trying. The first attempt reached the timeout.",
        "               ↓ Back to bottom · esc",
        "",
        "› Ask Codex to do anything",
        "",
        "  GPT-6-Luna high · ~ · Send Christmas greeting",
        "  Earlier messages available.  enter/esc latest",
    ]
    snap = _make_snapshot(lines)
    assert snap.is_alternate_buffer is True
    block = detect_block(snap, mode="auto", verify_artifact_paths=False)
    assert block is not None
    texts = [gl.text.strip() for gl in block.lines]
    assert texts == ["• I can keep trying. The first attempt reached the timeout."]


def test_detect_strips_gemini_neon_footer_even_without_percent() -> None:
    lines = [
        "────────────────────────────────────────────────────────────",
        "> Explain the bug",
        "",
        "  Here is the real output sentence.",
        "────────────────────────────────────────────────────────────",
        "> ",
        "────────────────────────────────────────────────────────────",
        "C:\\Users\\Moses                   Gemini Neon · xhigh · ▄",
    ]
    snap = _make_snapshot(lines)
    block = detect_block(snap, mode="auto", verify_artifact_paths=False)
    assert block is not None
    assert [gl.text.strip() for gl in block.lines] == ["Here is the real output sentence."]

