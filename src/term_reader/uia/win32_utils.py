"""Win32 window tracking, DPI coordinate mapping, click-through styles, and global hotkeys."""

from __future__ import annotations

import ctypes
import winreg
from ctypes import wintypes
from dataclasses import dataclass
from typing import Callable

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, QRectF, Signal
from PySide6.QtGui import QGuiApplication

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
dwmapi = ctypes.windll.dwmapi

# Win32 constants
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOPMOST = 0x00000008

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

DWMWA_EXTENDED_FRAME_BOUNDS = 9
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

MONITOR_DEFAULTTONEAREST = 2

# 64-bit safe GetWindowLongPtr / SetWindowLongPtr
_is_64bit = ctypes.sizeof(ctypes.c_void_p) == 8
if _is_64bit:
    GetWindowLongPtr = user32.GetWindowLongPtrW
    SetWindowLongPtr = user32.SetWindowLongPtrW
    GetWindowLongPtr.argtypes = [wintypes.HWND, ctypes.c_int]
    GetWindowLongPtr.restype = ctypes.c_ssize_t
    SetWindowLongPtr.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    SetWindowLongPtr.restype = ctypes.c_ssize_t
else:
    GetWindowLongPtr = user32.GetWindowLongW
    SetWindowLongPtr = user32.SetWindowLongW
    GetWindowLongPtr.argtypes = [wintypes.HWND, ctypes.c_int]
    GetWindowLongPtr.restype = ctypes.c_long
    SetWindowLongPtr.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    SetWindowLongPtr.restype = ctypes.c_long


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]


def get_foreground_hwnd() -> int:
    return int(user32.GetForegroundWindow() or 0)


def get_window_pid(hwnd: int) -> int:
    if not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return int(pid.value)


def get_process_name(pid: int) -> str:
    if not pid:
        return ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf_size = wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(512)
        ok = kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_size))
        if not ok:
            return ""
        full_path = buf.value
        name = full_path.rsplit("\\", 1)[-1].lower()
        if name.endswith(".exe"):
            name = name[:-4]
        return name
    finally:
        kernel32.CloseHandle(handle)


def get_window_class(hwnd: int) -> str:
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    length = user32.GetClassNameW(wintypes.HWND(hwnd), buf, 256)
    return buf.value[:length] if length > 0 else ""


def is_window_alive(hwnd: int) -> bool:
    """Return True if the HWND still exists (True even when minimized, False when closed)."""
    if not hwnd:
        return False
    return bool(user32.IsWindow(wintypes.HWND(hwnd)))


def is_window_usable(hwnd: int) -> bool:
    if not hwnd:
        return False
    return bool(
        user32.IsWindow(wintypes.HWND(hwnd))
        and user32.IsWindowVisible(wintypes.HWND(hwnd))
        and not user32.IsIconic(wintypes.HWND(hwnd))
    )


def is_windows_terminal_hwnd(hwnd: int) -> bool:
    if not is_window_usable(hwnd):
        return False
    cls = get_window_class(hwnd)
    if cls == "CASCADIA_HOSTING_WINDOW_CLASS":
        return True
    pid = get_window_pid(hwnd)
    return get_process_name(pid) == "windowsterminal"


def get_window_rect_physical(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return (x, y, width, height) in physical screen pixels."""
    if not hwnd or not user32.IsWindow(wintypes.HWND(hwnd)):
        return None
    rect = RECT()
    hr = dwmapi.DwmGetWindowAttribute(
        wintypes.HWND(hwnd),
        DWMWA_EXTENDED_FRAME_BOUNDS,
        ctypes.byref(rect),
        ctypes.sizeof(rect),
    )
    if hr != 0:
        if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            return None
    w = rect.right - rect.left
    h = rect.bottom - rect.top
    if w <= 0 or h <= 0:
        return None
    return (int(rect.left), int(rect.top), int(w), int(h))


def find_topmost_windows_terminal() -> int | None:
    """Enumerate top-level windows in Z-order and return the top visible Windows Terminal HWND."""
    found: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd: int, _lparam: int) -> bool:
        if is_windows_terminal_hwnd(int(hwnd)):
            found.append(int(hwnd))
            return False  # Stop at highest Z-order match
        return True

    user32.EnumWindows(_cb, 0)
    return found[0] if found else None


def is_hwnd_belonging_to_pid(hwnd: int, pid: int) -> bool:
    return bool(hwnd and get_window_pid(hwnd) == pid)


def apply_click_through(hwnd: int) -> None:
    """Make a window completely transparent to mouse/keyboard input and non-activating."""
    if not hwnd:
        return
    ex = GetWindowLongPtr(wintypes.HWND(hwnd), GWL_EXSTYLE)
    new_ex = ex | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
    SetWindowLongPtr(wintypes.HWND(hwnd), GWL_EXSTYLE, new_ex)
    user32.SetWindowPos(
        wintypes.HWND(hwnd),
        0,
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
    )


def apply_no_activate(hwnd: int) -> None:
    """Ensure clicking a floating widget does not steal keyboard focus from Windows Terminal."""
    if not hwnd:
        return
    ex = GetWindowLongPtr(wintypes.HWND(hwnd), GWL_EXSTYLE)
    new_ex = ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
    SetWindowLongPtr(wintypes.HWND(hwnd), GWL_EXSTYLE, new_ex)
    user32.SetWindowPos(
        wintypes.HWND(hwnd),
        0,
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
    )


def force_foreground_window(hwnd: int) -> None:
    """Bring a popup menu window to foreground so clicking anywhere outside dismisses it."""
    if not hwnd:
        return
    try:
        user32.AllowSetForegroundWindow(-1)
        user32.SetForegroundWindow(wintypes.HWND(hwnd))
    except Exception:
        pass


_MIC_CONSENT_PATH = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"
)


def get_active_microphone_apps() -> list[str]:
    """Return names of Windows apps currently recording from the microphone (LastUsedTimeStop == 0).

    Uses Windows 11's CapabilityAccessManager ConsentStore registry (<0.5 ms, zero dependencies).
    Catches Windows Voice Typing (Win+H), Wispr Flow, Superwhisper, Whisper, browsers, etc.
    """
    active: list[str] = []

    def _scan_key(key_path: str) -> None:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ) as key:
                subcount, _, _ = winreg.QueryInfoKey(key)
                for idx in range(subcount):
                    try:
                        subname = winreg.EnumKey(key, idx)
                    except OSError:
                        continue
                    subpath = f"{key_path}\\{subname}"
                    if subname.lower() == "nonpackaged":
                        _scan_key(subpath)
                        continue
                    try:
                        with winreg.OpenKey(
                            winreg.HKEY_CURRENT_USER, subpath, 0, winreg.KEY_READ
                        ) as sk:
                            start_val, _ = winreg.QueryValueEx(sk, "LastUsedTimeStart")
                            stop_val, _ = winreg.QueryValueEx(sk, "LastUsedTimeStop")
                            if int(start_val) > 0 and int(stop_val) == 0:
                                active.append(subname)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        continue
        except OSError:
            return

    _scan_key(_MIC_CONSENT_PATH)
    return active


def is_microphone_in_use() -> bool:
    """Return True if any Windows application is actively recording from the microphone."""
    return bool(get_active_microphone_apps())


def physical_rect_to_qt_logical(x: float, y: float, w: float, h: float) -> QRectF:
    """Convert Win32/UIA physical screen coordinates to Qt 6 logical coordinates (Per-Monitor DPI safe)."""
    cx = int(round(x + w / 2.0))
    cy = int(round(y + h / 2.0))
    pt = wintypes.POINT(cx, cy)
    hmon = user32.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
    if hmon:
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            dev_name = info.szDevice
            for screen in QGuiApplication.screens():
                if screen.name() == dev_name:
                    dpr = screen.devicePixelRatio() or 1.0
                    geo = screen.geometry()
                    lx = geo.x() + (x - info.rcMonitor.left) / dpr
                    ly = geo.y() + (y - info.rcMonitor.top) / dpr
                    return QRectF(lx, ly, w / dpr, h / dpr)
    primary = QGuiApplication.primaryScreen()
    dpr = (primary.devicePixelRatio() if primary else 1.0) or 1.0
    return QRectF(x / dpr, y / dpr, w / dpr, h / dpr)


@dataclass(frozen=True)
class HotkeyBinding:
    hotkey_id: int
    name: str
    modifiers: int
    vk: int


DEFAULT_HOTKEYS: list[HotkeyBinding] = [
    HotkeyBinding(1, "play_pause", MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x52),  # Ctrl+Alt+R
    HotkeyBinding(2, "stop", MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x53),        # Ctrl+Alt+S
    HotkeyBinding(3, "toggle_drawer", MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x44),  # Ctrl+Alt+D
]


class _NativeHotkeyFilter(QAbstractNativeEventFilter):
    def __init__(self, callback: Callable[[int], None]) -> None:
        super().__init__()
        self._callback = callback

    def nativeEventFilter(self, event_type: bytes, message: int):  # type: ignore[override]
        if event_type in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            msg = MSG.from_address(int(message))
            if msg.message == WM_HOTKEY:
                self._callback(int(msg.wParam))
                return True, 0
        return False, 0


class GlobalHotkeyManager(QObject):
    """Registers native Win32 global hotkeys without keyboard hooks or admin privileges."""

    triggered = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._registered: dict[int, str] = {}
        self._filter = _NativeHotkeyFilter(self._on_hotkey)

    def start(self, bindings: list[HotkeyBinding] | None = None) -> list[str]:
        """Install event filter and register hotkeys; returns list of registered binding names."""
        app = QGuiApplication.instance()
        if app is not None:
            app.installNativeEventFilter(self._filter)
        active: list[str] = []
        for b in bindings or DEFAULT_HOTKEYS:
            ok = user32.RegisterHotKey(None, b.hotkey_id, b.modifiers, b.vk)
            if ok:
                self._registered[b.hotkey_id] = b.name
                active.append(b.name)
        return active

    def stop(self) -> None:
        for hid in list(self._registered.keys()):
            user32.UnregisterHotKey(None, hid)
        self._registered.clear()
        app = QGuiApplication.instance()
        if app is not None:
            app.removeNativeEventFilter(self._filter)

    def _on_hotkey(self, hotkey_id: int) -> None:
        name = self._registered.get(hotkey_id)
        if name:
            self.triggered.emit(name)
