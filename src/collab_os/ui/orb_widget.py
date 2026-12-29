"""Procedural highlights and rim lighting. Never render the native child into a pixmap."""

from math import sin, tau

from PySide6.QtCore import QElapsedTimer, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QConicalGradient,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
    QRegion,
)
from PySide6.QtWidgets import QWidget

from collab_os.models import ControlState as State

from .theme import FRAME_MS, GUTTER, STATES


def tint(colour: str | QColor, alpha: int) -> QColor:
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
        self.timer.timeout.connect(self._refresh)

    def _refresh(self):
        self.update()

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
    def __init__(self, parent=None, *, size=20):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        phase = self.phase()
        accent = STATES[self.state].colour
        blue = self.state in (State.IDLE, State.AGENT_RUNNING)
        core = QColor("#061B57") if blue else QColor(accent).darker(420)
        cyan = QColor("#65F2FF") if blue else QColor(accent).lighter(150)
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.translate(self.width() / 2, self.height() / 2)
            p.scale(self.width() / 100, self.height() / 100)
            p.setPen(Qt.PenStyle.NoPen)
            glow = QRadialGradient(QPointF(), 50)
            glow.setColorAt(0.64, tint(accent, int(135 + 35 * sin(phase))))
            glow.setColorAt(1, tint(accent, 0))
            p.setBrush(glow)
            p.drawEllipse(QPointF(), 50, 50)

            radius = 40 + 1.3 * sin(phase)
            lens = QPainterPath()
            lens.addEllipse(QPointF(), radius, radius)
            body = QRadialGradient(QPointF(), radius, QPointF(9, -9))
            body.setColorAt(0, core)
            body.setColorAt(0.48, QColor("#114BC6") if blue else QColor(accent).darker(170))
            body.setColorAt(0.84, QColor(accent))
            body.setColorAt(0.96, cyan)
            body.setColorAt(1, QColor(accent).darker(135))
            p.fillPath(lens, body)
            p.setClipPath(lens)
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Screen)
            # A rotating band refracted across the lens and counter-rotating rim.
            p.save()
            p.rotate(phase * 360 / tau - 32)
            p.scale(1.22, 0.72)
            band = QRadialGradient(QPointF(0, -16), 53)
            band.setColorAt(0.32, tint(accent, 0))
            band.setColorAt(0.68, tint(cyan, 125))
            band.setColorAt(0.76, tint("#D4FFFF", 205))
            band.setColorAt(0.8, tint(cyan, 174))
            band.setColorAt(1, tint(accent, 0))
            p.setBrush(band)
            p.drawEllipse(QPointF(0, -16), 53, 53)
            p.restore()
            rim = QConicalGradient(QPointF(), -phase * 360 / tau)
            for t, alpha in ((0, 0), (0.25, 212), (0.53, 0), (0.8, 154), (1, 0)):
                rim.setColorAt(t, tint(cyan, alpha))
            p.setPen(QPen(rim, 5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(), radius - 3, radius - 3)

            gloss = QLinearGradient(0, -38, 0, -3)
            gloss.setColorAt(0, tint("#FFFFFF", 207))
            gloss.setColorAt(0.45, tint("#FFFFFF", 74))
            gloss.setColorAt(1, tint("#FFFFFF", 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(gloss)
            p.rotate(-14)
            p.drawEllipse(QRectF(-29, -37, 58, 34))


class GlowFrame(_Animated):
    """Overlapping translucent strokes stay in the gutter outside the native surface."""

    def _refresh(self):
        # A breathing rim should never invalidate a desktop-sized rectangle.
        inner = self.rect().adjusted(GUTTER, GUTTER, -GUTTER, -GUTTER)
        self.update(QRegion(self.rect()).subtracted(QRegion(inner)))

    def paintEvent(self, event):
        inner = QRectF(self.rect()).adjusted(GUTTER, GUTTER, -GUTTER, -GUTTER)
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.state == State.STOPPED:
                p.setPen(QPen(QColor(255, 255, 255, 26), 1))
                p.drawRoundedRect(inner.adjusted(-0.5, -0.5, 0.5, 0.5), 12, 12)
                return
            appearance = STATES[self.state]
            amount = {State.IDLE: 0.46, State.HUMAN_CONTROL: 0.64}.get(self.state, 0.88)
            if appearance.period_ms:
                amount *= 0.78 + 0.22 * sin(self.phase())
            for spread, alpha in ((8, 7), (6.5, 11), (5, 17), (3.5, 27), (2.2, 44), (1.1, 95)):
                d = spread / 2
                p.setPen(QPen(tint(appearance.colour, round(alpha * amount)), spread))
                p.drawRoundedRect(inner.adjusted(-d, -d, d, d), 9 + d, 9 + d)
