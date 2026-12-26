"""Persistent configuration and Windows startup registry helpers."""

from __future__ import annotations

import json
import os
import sys
import winreg
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

APP_NAME = "TermReader"
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"

CURATED_EDGE_VOICES: list[tuple[str, str]] = [
    ("en-GB-RyanNeural", "Ryan (UK Male — Crisp)"),
    ("en-US-AvaMultilingualNeural", "Ava Multilingual (Warm Female)"),
    ("en-US-AndrewMultilingualNeural", "Andrew Multilingual (Warm Male)"),
    ("en-US-BrianMultilingualNeural", "Brian Multilingual (Calm Male)"),
    ("en-US-EmmaMultilingualNeural", "Emma Multilingual (Clear Female)"),
    ("en-GB-SoniaNeural", "Sonia (UK Female)"),
    ("en-US-AriaNeural", "Aria (US Female)"),
    ("en-AU-WilliamMultilingualNeural", "William Multilingual (AU Male)"),
]

LEGACY_VOICE_ALIASES: dict[str, str] = {
    "en-AU-WilliamNeural": "en-AU-WilliamMultilingualNeural",
}

SPEED_STEPS: list[float] = [0.75, 0.9, 1.0, 1.15, 1.25, 1.5, 1.75, 2.0]

HIGHLIGHT_PRESETS: dict[str, dict[str, str]] = {
    "amber_sky": {
        "label": "Sky + Amber (Default)",
        "sentence_rgba": "56,189,248,38",
        "word_rgba": "250,204,21,95",
        "word_border": "#FACC15",
    },
    "emerald_mint": {
        "label": "Emerald + Mint",
        "sentence_rgba": "16,185,129,34",
        "word_rgba": "52,211,153,95",
        "word_border": "#34D399",
    },
    "violet_cyan": {
        "label": "Violet + Cyan",
        "sentence_rgba": "139,92,246,42",
        "word_rgba": "34,211,238,95",
        "word_border": "#22D3EE",
    },
}


def get_config_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = Path(appdata) / APP_NAME
    else:
        base = Path.home() / ".config" / "term-reader"
    base.mkdir(parents=True, exist_ok=True)
    return base


def get_config_path() -> Path:
    return get_config_dir() / "config.json"


@dataclass
class AppConfig:
    voice: str = "en-GB-RyanNeural"
    speed: float = 1.15
    volume: float = 0.95
    smart_prose: bool = True
    skip_thoughts: bool = True
    pause_on_mic: bool = True
    code_block_min_lines: int = 5
    auto_scroll: bool = True
    live_append: bool = True
    highlight_preset: str = "amber_sky"
    drawer_width: int = 430
    recent_artifacts: list[str] = field(default_factory=list)

    def next_speed(self) -> float:
        for step in SPEED_STEPS:
            if step > self.speed + 1e-6:
                self.speed = step
                return self.speed
        self.speed = SPEED_STEPS[0]
        return self.speed

    def highlight_colors(self) -> dict[str, str]:
        return HIGHLIGHT_PRESETS.get(self.highlight_preset, HIGHLIGHT_PRESETS["amber_sky"])

    def add_recent_artifact(self, path: str) -> None:
        norm = str(Path(path).resolve())
        items = [p for p in self.recent_artifacts if p.lower() != norm.lower()]
        items.insert(0, norm)
        self.recent_artifacts = items[:10]

    def save(self, path: Path | None = None) -> None:
        target = path or get_config_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path | None = None) -> AppConfig:
        target = path or get_config_path()
        if not target.exists():
            return cls()
        try:
            raw: dict[str, Any] = json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            return cls()
        valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in raw.items() if k in valid_fields}
        if "voice" in filtered:
            filtered["voice"] = LEGACY_VOICE_ALIASES.get(
                str(filtered["voice"]), filtered["voice"]
            )
        return cls(**filtered)


def get_launcher_command() -> str:
    """Return silent startup command for HKCU Run key."""
    # Prefer the bundled launch_term_reader.vbs if running from project directory
    project_root = Path(__file__).resolve().parents[2]
    vbs = project_root / "launch_term_reader.vbs"
    if vbs.exists():
        return f'wscript.exe "{vbs}"'
    python_exe = Path(sys.executable)
    pythonw = python_exe.with_name("pythonw.exe")
    exe = pythonw if pythonw.exists() else python_exe
    return f'"{exe}" -m term_reader'


def is_start_with_windows_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, APP_NAME)
            return bool(val)
    except FileNotFoundError:
        return False
    except OSError:
        return False


def set_start_with_windows(enabled: bool) -> bool:
    """Toggle Windows auto-start in HKCU Run registry key."""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            if enabled:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, get_launcher_command())
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False
