"""CLI / GUI entry point for TermReader."""

from __future__ import annotations

import argparse
import ctypes
import logging
import os
import sys

os.environ.setdefault("QT_LOGGING_RULES", "qt.multimedia.ffmpeg=false")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from term_reader.app import TermReaderApp
from term_reader.ui.tray import build_tray_icon


def _acquire_single_instance_mutex() -> int | None:
    """Prevent accidental duplicate tray instances using a named Windows mutex."""
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, "Global\\TermReaderSingleInstanceMutex_v1")
    ERROR_ALREADY_EXISTS = 183
    if not handle:
        return None
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return int(handle)


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="term-reader",
        description="Universal Windows Terminal read-aloud companion.",
    )
    parser.add_argument(
        "--debug", action="store_true", help="Enable verbose diagnostic logging."
    )
    parser.add_argument(
        "--open-artifact",
        metavar="PATH",
        help="Open a Markdown artifact immediately in the Reader Drawer.",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("comtypes").setLevel(logging.WARNING)

    mutex = _acquire_single_instance_mutex()
    if mutex is None:
        logging.info("TermReader is already running in the system tray.")
        return 0

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    qt_app = QApplication(sys.argv)
    qt_app.setApplicationName("TermReader")
    qt_app.setQuitOnLastWindowClosed(False)
    qt_app.setWindowIcon(build_tray_icon())

    controller = TermReaderApp(qt_app)
    qt_app.aboutToQuit.connect(controller.shutdown)

    if args.open_artifact:
        controller.open_artifact_file(args.open_artifact)

    try:
        return qt_app.exec()
    finally:
        ctypes.windll.kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    raise SystemExit(main())
