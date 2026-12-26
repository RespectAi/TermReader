# TermReader

A lightweight, universal Windows Terminal read-aloud companion with click-through dual highlighting, line-exact auto-scrolling, live streaming support, and a docked Markdown artifact reader.

TermReader works automatically across **any CLI agent or shell inside Windows Terminal** (`agy`, `codex`, Claude Code, PowerShell, CMD, WSL, etc.) without shell wrappers, terminal proxies, or agent plugins.

## Features

- **Universal Windows Terminal Integration:** Reads the live `TermControl` buffer via Windows COM UI Automation v3 (`CUIAutomation8`) and pins a compact, non-activating dark-glass `▶ Read` pill to the top-right corner of the active pane.
- **Click-Through Dual Highlighting:** Renders a translucent sentence band and smoothly gliding word box directly over Windows Terminal text while passing all clicks, scrolls, and keystrokes straight through (with 3 selectable highlight color presets).
- **Exact 1-Line Auto-Scrolling:** Uses Windows Terminal's `ScrollBar` `RangeValuePattern` to follow long outputs line by line, yielding cleanly whenever you manually scroll (with a 1-click **Follow** chip to re-lock).
- **Smart Auto-Detect & Live-Append Streaming:** Reads your highlighted text selection first; otherwise detects the latest agent reply or command output above TUI input boxes, spinners, and model footers, and appends newly streamed paragraphs as an agent finishes writing.
- **Smart Prose Mode:** Cleans Markdown syntax and ASCII box borders, unwraps terminal hard-wraps, skips verbose agent thinking blocks and tool-call logs, strips sequential artifact line-number gutters, shortens verbose paths/URLs, and replaces long code blocks (`>= 5` lines) with a brief spoken cue — with a 1-click **Prose / All** toggle.
- **Natural Online Voices + Synchronized Offline Fallback:**
  - Streams Microsoft Edge Neural voices (including `Andrew`, `Ava`, `Brian`, `Emma`, and `William` Multilingual Neural, plus `Ryan`, `Sonia`, and `Aria`) with native millisecond `WordBoundary` timestamps.
  - Automatically retries transient drops, falls back to another online Edge Neural voice if Microsoft drops a specific voice, and falls back to fast local Windows 11 OneCore / SAPI5 voices when offline (parsing SAPI5's native WAV `EVNT` chunk for accurate word-level highlight sync), with automatic background online recovery and a 1-click **`Offline ↻`** reconnect button.
- **Dictation-Safe Microphone Guard:** Automatically pauses speech if Windows reports an active microphone so voice dictation never picks up TermReader's audio.
- **Tab & Window Lifecycle Awareness:** Stops reading automatically if you close the source terminal window or tab, and hides the terminal overlay while keeping audio playing if you switch to another tab.
- **Docked Reader Drawer & `.md` Artifact Support:** Pop out a side Reader Drawer (`📖` or `Ctrl+Alt+D`), click any sentence to seek, or open/drag-and-drop any Markdown file. Detected `.md` artifact paths also appear as 1-click chips on the pill.
- **System Tray & Auto-Start:** Runs quietly in the Windows system tray with an optional **Start with Windows** toggle (`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`).

## Requirements

- **OS:** Windows 11 (or Windows 10) with **Windows Terminal** (`WindowsTerminal.exe`)
- **Python:** 3.11+
- **Package Manager:** [uv](https://docs.astral.sh/uv/) (recommended) or `pip`

## Installation

```powershell
git clone https://github.com/RespectAi/TermReader.git
cd TermReader
uv sync --extra dev
```

*(Using `pip` instead of `uv`: `python -m venv .venv`, `.\.venv\Scripts\Activate.ps1`, then `pip install -e ".[dev]"`.)*

## Running TermReader

### Silent background launch (no console window)
Double-click `launch_term_reader.vbs` or run:
```powershell
wscript.exe .\launch_term_reader.vbs
```
You can also enable **Start with Windows** from the floating pill's `⚙` settings menu or by right-clicking the TermReader system tray icon.

### Command-line launch
```powershell
# Normal / verbose debug logging
uv run term-reader --debug

# Open a Markdown artifact directly in the Reader Drawer
uv run term-reader --open-artifact path\to\document.md
```

## Global Shortcuts

| Shortcut | Action |
| :--- | :--- |
| `Ctrl+Alt+R` | Read latest output / selection, or Play / Pause |
| `Ctrl+Alt+S` | Stop reading & clear highlight |
| `Ctrl+Alt+D` | Toggle docked Reader Drawer |

## Configuration

Settings are saved automatically in `%APPDATA%\TermReader\config.json` (voice, speed, Smart Prose Mode, skip agent thoughts, microphone auto-pause, highlight preset, auto-scroll, live-append, and recent artifacts).

> [!TIP]
> **Voice Stability:** Lighter or standard voices (such as `Ava`, `Emma`, `Aria`, `Ryan`, `Sonia`, or the built-in local Windows OneCore / SAPI5 system voices on your machine) are generally more stable and less prone to server-side connection drops than heavier or higher-load HD / Multilingual neural voices (such as `Andrew Multilingual`). If you experience occasional reconnects or offline fallbacks, switching to a lighter voice like `Ava`, `Emma`, `Aria`, or `Ryan` typically provides the most reliable playback.

## Project Structure

```text
src/term_reader/
├── __main__.py            # Single-instance entry point & CLI flags
├── app.py                 # Main coordinator (focus, tabs, playback, highlights, drawer)
├── config.py              # Persistent AppConfig & Windows Run-key startup helpers
├── uia/
│   ├── terminal_bridge.py # STA COM UIA v3 (CUIAutomation8) Windows Terminal worker
│   └── win32_utils.py     # Win32 window styles, DPI mapping, hotkeys, mic consent check
├── text/
│   ├── block_detector.py  # Selection/latest-reply detection, TUI chrome & artifact parsing
│   ├── cleaner.py         # Smart Prose cleaner, 1:1 char-to-grid map & gutter stripping
│   └── live_tailer.py     # Streaming output delta detection
├── tts/
│   ├── edge_engine.py     # Async Microsoft Edge Neural TTS + WordBoundary alignment
│   ├── sapi_engine.py     # Offline Windows OneCore/SAPI5 WAV + EVNT chunk timing parser
│   ├── pipeline.py        # Lookahead TTS queue, fallback/recovery & 60 Hz word clock
│   └── models.py          # WordTiming, SynthesizedClip & speed conversions
└── ui/
    ├── floating_pill.py   # Non-activating floating top-right Read pill & settings menu
    ├── highlight_overlay.py # Click-through dual-highlight overlay over TermControl
    ├── reader_drawer.py   # Docked Markdown & long-output Reader Drawer
    └── tray.py            # Windows system tray icon & menu
tests/                     # Unit & integration tests (pytest)
launch_term_reader.vbs     # Zero-console silent Windows launcher
```

## Running Tests

```powershell
uv run pytest -v
```

## License

MIT License — see [LICENSE](LICENSE) for details.
