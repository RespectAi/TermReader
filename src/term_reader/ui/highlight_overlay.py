"""Transparent, click-through dual-highlight overlay pinned over Windows Terminal."""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

from term_reader.uia.win32_utils import apply_click_through, physical_rect_to_qt_logical


def _parse_rgba(spec: str, fallback: tuple[int, int, int, int]) -> QColor:
    try:
        parts = [int(p.strip()) for p in spec.split(",")]
        if len(parts) == 4:
            return QColor(parts[0], parts[1], parts[2], parts[3])
    except Exception:
        pass
    return QColor(*fallback)


class HighlightOverlay(QWidget):
    """Click-through transparent window drawing soft sentence band + crisp gliding word box."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._pane_logical = QRectF()
        self._sentence_rects: list[QRectF] = []
        self._target_word_rects: list[QRectF] = []
        self._display_word_rects: list[QRectF] = []

        self._sentence_color = QColor(56, 189, 248, 38)
        self._word_fill = QColor(250, 204, 21, 95)
        self._word_border = QColor("#FACC15")

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(16)
        self._anim_timer.timeout.connect(self._step_animation)

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        try:
            apply_click_through(int(self.winId()))
        except Exception:
            pass

    def set_color_preset(self, colors: dict[str, str]) -> None:
        self._sentence_color = _parse_rgba(colors.get("sentence_rgba", ""), (56, 189, 248, 38))
        self._word_fill = _parse_rgba(colors.get("word_rgba", ""), (250, 204, 21, 95))
        self._word_border = QColor(colors.get("word_border", "#FACC15"))
        self.update()

    def set_pane_rect_physical(self, pane_rect: tuple[float, float, float, float]) -> None:
        logical = physical_rect_to_qt_logical(*pane_rect)
        if logical.width() < 20 or logical.height() < 20:
            return
        self._pane_logical = logical
        target_geo = logical.toAlignedRect()
        if self.geometry() != target_geo:
            self.setGeometry(target_geo)

    def set_highlights_physical(
        self,
        sentence_rects: list[tuple[float, float, float, float]],
        word_rects: list[tuple[float, float, float, float]],
    ) -> None:
        """Update dual highlight rectangles from physical screen coordinates."""
        if self._pane_logical.isEmpty():
            return
        origin_x = self._pane_logical.x()
        origin_y = self._pane_logical.y()

        def _to_local(phys: tuple[float, float, float, float]) -> QRectF:
            lr = physical_rect_to_qt_logical(*phys)
            return QRectF(lr.x() - origin_x, lr.y() - origin_y, lr.width(), lr.height())

        self._sentence_rects = [_to_local(r) for r in sentence_rects]
        new_words = [_to_local(r) for r in word_rects]
        self._target_word_rects = new_words

        # Smoothly glide when moving horizontally on the same single line; snap across rows
        if (
            len(new_words) == 1
            and len(self._display_word_rects) == 1
            and abs(new_words[0].y() - self._display_word_rects[0].y()) < 4.0
        ):
            if not self._anim_timer.isActive():
                self._anim_timer.start()
        else:
            self._display_word_rects = list(new_words)
            self._anim_timer.stop()

        if self._sentence_rects or self._display_word_rects:
            if not self.isVisible():
                self.show()
                try:
                    apply_click_through(int(self.winId()))
                except Exception:
                    pass
        self.update()

    def clear_highlights(self) -> None:
        self._anim_timer.stop()
        self._sentence_rects = []
        self._target_word_rects = []
        self._display_word_rects = []
        self.update()
        if self.isVisible():
            self.hide()

    def _step_animation(self) -> None:
        if len(self._display_word_rects) != 1 or len(self._target_word_rects) != 1:
            self._display_word_rects = list(self._target_word_rects)
            self._anim_timer.stop()
            self.update()
            return

        cur = self._display_word_rects[0]
        tgt = self._target_word_rects[0]
        alpha = 0.72
        nx = cur.x() + (tgt.x() - cur.x()) * alpha
        ny = cur.y() + (tgt.y() - cur.y()) * alpha
        nw = cur.width() + (tgt.width() - cur.width()) * alpha
        nh = cur.height() + (tgt.height() - cur.height()) * alpha

        if abs(nx - tgt.x()) < 0.6 and abs(nw - tgt.width()) < 0.6:
            self._display_word_rects = [tgt]
            self._anim_timer.stop()
        else:
            self._display_word_rects = [QRectF(nx, ny, nw, nh)]
        self.update()

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        if not self._sentence_rects and not self._display_word_rects:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Layer 1: Soft active sentence band
        if self._sentence_rects:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._sentence_color)
            for rect in self._sentence_rects:
                padded = rect.adjusted(-2.0, -0.5, 2.0, 0.5)
                path = QPainterPath()
                path.addRoundedRect(padded, 4.0, 4.0)
                painter.drawPath(path)

        # Layer 2: Crisp glowing active word highlight
        if self._display_word_rects:
            border_color = QColor(self._word_border)
            border_color.setAlpha(210)
            pen = QPen(border_color, 1.5)
            painter.setPen(pen)
            painter.setBrush(self._word_fill)
            for rect in self._display_word_rects:
                padded = rect.adjusted(-2.0, -1.0, 2.0, 1.0)
                path = QPainterPath()
                path.addRoundedRect(padded, 4.0, 4.0)
                painter.drawPath(path)

        painter.end()
