"""Procedural highlights and rim lighting. Never render the native child into a pixmap."""

from math import cos, sin, tau

from PySide6.QtCore import QElapsedTimer, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPen, QRadialGradient
from PySide6.QtWidgets import QWidget

from collab_os.models import ControlState as State

from .theme import FRAME_MS, STATES


def tint(colour: str, alpha: int) -> QColor:
    result = QColor(colour)
    result.setAlpha(alpha)
    return result


class _Animated(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.state = State.STOPPED
        self.clock = QElapsedTimer()
        self.clock.start()
        self.timer = QTimer(self, interval=FRAME_MS)
        self.timer.timeout.connect(self.update)

    def set_state(self, state: State) -> None:
        if self.state != state:
            self.state = state
            self._animate()
            self.update()

    def _animate(self):
        if STATES[self.state].period_ms and self.isVisible() and not self.window().isMinimized():
            self.timer.start()
        else:
            self.timer.stop()

    def showEvent(self, event):
        self._animate()

    def hideEvent(self, event):
        self.timer.stop()

    def phase(self):
        period = STATES[self.state].period_ms
        return tau * (self.clock.elapsed() % period) / period if period else 0.0


class OrbWidget(_Animated):
    def __init__(self, parent=None, *, size=42):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        phase = self.phase()
        colour = STATES[self.state].colour
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.translate(self.width() / 2, self.height() / 2)
            p.scale(self.width() / 100, self.height() / 100)
            p.setPen(Qt.PenStyle.NoPen)

            def light(x, y, radius, stops):
                gradient = QRadialGradient(QPointF(x, y), radius)
                for at, value in stops:
                    gradient.setColorAt(at, value)
                p.setBrush(gradient)
                p.drawEllipse(QPointF(x, y), radius, radius)

            glow = "#AD6373" if self.state == State.STOPPED else colour
            light(
                0,
                0,
                50,
                [(0, tint(glow, 180)), (0.5, tint(glow, 85 + int(24 * sin(phase)))), (1, tint(glow, 0))],
            )
            r = 26 + sin(phase) * 1.1
            sphere = QRadialGradient(QPointF(), r, QPointF(-10, -12))
            for at, value in [
                (0, "#F8FFFF"),
                (0.23, QColor(colour).lighter(165)),
                (0.62, colour),
                (0.92, QColor(colour).darker(208)),
                (1, QColor(colour).lighter(136)),
            ]:
                sphere.setColorAt(at, value)
            p.setBrush(sphere)
            p.drawEllipse(QPointF(), r, r)
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Screen)
            light(10 * cos(phase), 9 * sin(phase), 16, [(0, tint("#DFF8FF", 200)), (1, tint(colour, 0))])
            light(-8 * sin(phase), 15, 13, [(0, tint(colour, 225)), (1, tint(colour, 0))])
            p.rotate(28 * cos(phase) - 35)
            p.setPen(QPen(tint("#FFFFFF", 175), 1.3))
            p.drawArc(QRectF(-23, -23, 46, 46), 45 * 16, 73 * 16)


class GlowFrame(_Animated):
    """Draw only in the gutter outside the native surface."""

    def paintEvent(self, event):
        colour = STATES[self.state].colour
        strength = {State.STOPPED: 0.17, State.IDLE: 0.55}.get(self.state, 0.94)
        if STATES[self.state].period_ms:
            strength *= 0.8 + 0.2 * sin(self.phase())
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            for i, alpha in enumerate((232, 89, 48, 29, 16, 8)):
                d = 5.5 - i
                p.setPen(QPen(tint(colour, int(strength * alpha)), 1.2))
                p.drawRoundedRect(QRectF(self.rect()).adjusted(d, d, -d, -d), 10 + i, 10 + i)
