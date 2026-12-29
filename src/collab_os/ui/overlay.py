"""Composited view of arbiter telemetry. No input is forwarded to Xephyr."""

from __future__ import annotations

from dataclasses import dataclass
from math import hypot

from PySide6.QtCore import QElapsedTimer, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from collab_os.models import ControlState as State

from .controller import UiEventLike
from .orb_widget import tint
from .theme import (
    BLUE,
    FRAME_MS,
    MOVE_MS,
    RIPPLE_MS,
    STATES,
    TAKEOVER_STATES,
    TOAST_MS,
    guard_message,
)
from .viewport import ViewportTransform


@dataclass(slots=True)
class Motion:
    op_id: str
    start: int
    duration: int
    origin: QPointF
    target: QPointF

    def position(self, now):
        progress = min(1, (now - self.start) / self.duration)
        return self.origin + (self.target - self.origin) * (1 - (1 - progress) ** 3)


class ViewportOverlayWindow(QWidget):
    takeoverRequested = Signal(str)

    def __init__(self, parent):
        super().__init__(
            parent,
            Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.state = State.STOPPED
        self.context = None
        self.transform = None
        self.hover = self.taking = self.closed = False
        self.clock = QElapsedTimer()
        self.clock.start()
        self.timer = QTimer(self, interval=FRAME_MS)
        self.timer.timeout.connect(self._advance)
        self.clear_animations()

    def clear_animations(self):
        self.timer.stop()
        self.motion: Motion | None = None
        self.ripples: list[tuple[QPointF, int]] = []
        self.message = self.toast = ""
        self.message_until = self.toast_until = self.scan_until = 0
        self.update()

    def sync_geometry(self, rect: QRect, transform: ViewportTransform | None = None) -> None:
        if self.closed or rect.isEmpty():
            self.hide()
            return
        self.transform = transform or ViewportTransform(
            rect.width(), rect.height(), 0, 0, rect.width(), rect.height()
        )
        self.setGeometry(rect)
        self.update()

    def set_context(self, workspace_id, generation):
        if self.context != (workspace_id, generation):
            self.clear_animations()
            self.context = workspace_id, generation

    def set_control_state(self, state: State) -> None:
        self.state = state
        if state in (State.HUMAN_CONTROL, State.STOPPED):
            self.hide()
            self.clear_animations()
        self.update()

    def enterEvent(self, event):
        self.hover = True
        self.update()

    def leaveEvent(self, event):
        self.hover = False
        self.update()

    def mousePressEvent(self, event):
        event.accept()
        if event.button() == Qt.MouseButton.LeftButton and self.state in TAKEOVER_STATES and not self.taking:
            self.takeoverRequested.emit("viewport_click")

    def wheelEvent(self, event):
        event.accept()

    def _matches(self, event):
        if not self.motion or self.motion.op_id != event.op_id:
            return False
        return (event.x, event.y) == (self.motion.target.x(), self.motion.target.y())

    def consume_event(self, event: UiEventLike) -> None:
        if self.closed or self.state in (State.STOPPED, State.HUMAN_CONTROL):
            return
        if self.context is not None and (event.workspace_id, event.generation) != self.context:
            return
        now = self.clock.elapsed()
        if event.event == "workspace_attached":
            self.clear_animations()
            return
        if event.phase in ("rejected", "discarded", "failed"):
            if self.motion and event.op_id and event.op_id == self.motion.op_id:
                self.motion = None
            self.toast = (
                f"操作未完成 · {event.code}" if event.phase == "failed" else guard_message(event.code)
            )
            self.toast_until = now + TOAST_MS
        elif event.action_generation not in (None, event.generation) or event.code != "OK":
            return
        elif event.event == "observe_ok":
            self.message = "正在观察"
            self.message_until = self.scan_until = now + 450
        elif event.event in ("click_authorized", "click_done"):
            if not self.transform or not event.op_id:
                return
            t = self.transform
            if (event.width, event.height) != (t.source_width, t.source_height):
                return
            try:
                t.map_point(event.x, event.y)
            except ValueError:
                return
            if event.event == "click_authorized":
                target = QPointF(event.x, event.y)
                origin = (
                    self.motion.position(now)
                    if self.motion
                    else QPointF(t.source_width / 2, t.source_height / 2)
                )
                distance = hypot(target.x() - origin.x(), target.y() - origin.y())
                duration = int(min(240, 120 + distance * MOVE_MS / 1024))
                self.motion = Motion(event.op_id, now, duration, origin, target)
            elif self._matches(event):
                arrival = self.motion.start + self.motion.duration
                self.ripples.append((self.motion.target, max(now, arrival)))
                self.motion.op_id = ""  # consume once
        elif event.event == "type_text_done":
            self.message = (
                f"输入「{event.text_preview}」"
                if event.text_preview and (event.text_length or 0) <= 16
                else f"输入 {event.text_length or 0} 个字符"
            )
            self.message_until = now + 900
        elif event.event == "press_done":
            self.message = "Enter" if event.key == "Return" else event.key
            self.message_until = now + 900
        else:
            return
        if self.isVisible() and not self.timer.isActive():
            self.timer.start()
        self.update()

    def _advance(self):
        now = self.clock.elapsed()
        self.ripples = [(point, ts) for point, ts in self.ripples if now < ts + RIPPLE_MS]
        moving = self.motion and now < self.motion.start + self.motion.duration
        if not (moving or self.ripples or now < max(self.toast_until, self.message_until, self.scan_until)):
            self.timer.stop()
        elif not self.timer.isActive():
            self.timer.start()
        self.update()

    def showEvent(self, event):
        self._advance()

    def hideEvent(self, event):
        self.hover = False
        self.timer.stop()

    def shutdown(self) -> None:
        self.closed = True
        self.hide()
        self.clear_animations()

    def _pill(self, p, label, y, *, alert=False):
        width = min(self.width() - 16, p.fontMetrics().horizontalAdvance(label) + 36)
        if width <= 0:
            return
        rect = QRectF((self.width() - width) / 2, y, width, 36)
        fill = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        fill.setColorAt(0, tint("#792438" if alert else "#383F50", 235))
        fill.setColorAt(1, tint("#411925" if alert else "#10141D", 222))
        p.setPen(QPen(tint("#FF95A7" if alert else "#FFFFFF", 95), 1))
        p.setBrush(fill)
        p.drawRoundedRect(rect, 18, 18)
        p.setPen(QColor("#FFF5F6" if alert else "#F4F8FF"))
        p.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)

    def _point(self, source):
        return QPointF(*self.transform.project(source.x(), source.y()))

    def paintEvent(self, event):
        if not self.transform:
            return
        now = self.clock.elapsed()
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            colour = STATES[self.state].colour
            for i in range(12):
                p.setPen(QPen(tint(colour, int(107 * (1 - i / 12) ** 3)), 1.2))
                p.drawRect(QRectF(self.rect()).adjusted(i + 0.5, i + 0.5, -i - 0.5, -i - 0.5))
            if now < self.scan_until:
                y = (1 - (self.scan_until - now) / 450) * self.height()
                light = QLinearGradient(0, y - 60, 0, y)
                light.setColorAt(0, tint(BLUE, 0))
                light.setColorAt(1, tint(BLUE, 54))
                p.fillRect(QRectF(0, y - 60, self.width(), 60), light)
            p.setBrush(Qt.BrushStyle.NoBrush)
            for target, start in self.ripples:
                for delay in (0, 85):
                    age = (now - start - delay) / (RIPPLE_MS - delay)
                    if 0 <= age <= 1:
                        radius = 4 + 28 * (1 - (1 - age) ** 2)
                        p.setPen(QPen(tint(BLUE, int(235 * (1 - age))), 2.3))
                        p.drawEllipse(self._point(target), radius, radius)
            if self.motion:
                p.save()
                p.translate(self._point(self.motion.position(now)))
                p.setPen(
                    QPen(
                        QColor("white"),
                        1.6,
                        Qt.PenStyle.SolidLine,
                        Qt.PenCapStyle.RoundCap,
                        Qt.PenJoinStyle.RoundJoin,
                    )
                )
                p.setBrush(QColor("#1289FF"))
                p.drawPolygon(QPolygonF([QPointF(x, y) for x, y in [(0, 0), (19, 13), (11, 14), (8, 22)]]))
                p.restore()
            if now < self.message_until:
                self._pill(p, self.message, 18)
            if now < self.toast_until:
                self._pill(p, self.toast, 62 if now < self.message_until else 18, alert=True)
            if self.state == State.HANDOFF_PENDING or self.taking:
                self._pill(p, "正在交接…", self.height() - 56)
            elif self.hover and self.state in TAKEOVER_STATES:
                self._pill(p, "点击画面立即接管控制权", self.height() - 56)
