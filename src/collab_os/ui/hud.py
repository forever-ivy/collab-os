"""Frameless title drag region and controls, independent of the X11 surface."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QWidget,
)

from collab_os.models import ControlState as State

from .orb_widget import OrbWidget
from .theme import HUD_HEIGHT, STATES, TAKEOVER_STATES, TEXT, TOAST_MS

if TYPE_CHECKING:
    from .a11y import StatusAnnouncer


def button(label, style="", tip="", *, accessible_name="", accessible_description=""):
    item = QPushButton(label)
    item.setObjectName(style)
    item.setFixedHeight(28)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    if tip:
        item.setToolTip(tip)
    item.setAccessibleName(accessible_name or tip or label)
    if accessible_description:
        item.setAccessibleDescription(accessible_description)
    return item


class _WindowDot(QAbstractButton):
    def __init__(self, close):
        super().__init__()
        self.is_close = close
        self.setFixedSize(19, 28)
        self.setToolTip("关闭" if close else "最小化")
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setAccessibleName(self.toolTip())
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.translate(self.width() / 2, self.height() / 2)
            p.setPen(Qt.PenStyle.NoPen)
            colour = QColor("#FF5F57" if self.is_close else "#FEBC2E")
            p.setBrush(colour if self.underMouse() else QColor(255, 255, 255, 56))
            p.drawEllipse(QPointF(), 5.5, 5.5)
            if self.underMouse():
                p.setPen(QPen(QColor(32, 15, 6, 180), 1.2))
                if self.is_close:
                    p.drawLine(-2, -2, 2, 2)
                    p.drawLine(-2, 2, 2, -2)
                else:
                    p.drawLine(-3, 0, 3, 0)


class _Tool(QPushButton):
    def __init__(self, name, tip):
        super().__init__()
        self.name = name
        self.setObjectName("icon")
        self.setFixedSize(28, 28)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(tip)
        self.setAccessibleName(tip)

    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.translate(14, 14)
            colour = QColor(TEXT if self.isChecked() or self.underMouse() else "#B3BBCA")
            if not self.isEnabled():
                colour.setAlpha(90)
            p.setPen(
                QPen(colour, 1.45, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            )
            if self.name == "pin":
                p.rotate(35)
                points = [(-4, -7), (4, -7), (3, -5), (3, -1), (5, 2), (-5, 2), (-3, -1), (-3, -5)]
                p.drawPolygon(QPolygonF([QPointF(x, y) for x, y in points]))
                p.drawLine(0, 2, 0, 8)
            else:
                p.drawRoundedRect(QRectF(-7.5, -6.5, 15, 13), 2.5, 2.5)
                p.drawLine(QPointF(2.5, -6), QPointF(2.5, 6))
                p.drawLine(-4, -2, -1, -2)
                p.drawLine(-4, 1, -2, 1)


class Segment(QFrame):
    changed = Signal(str)

    def __init__(self, choices=(("mousepad", "Mousepad"), ("firefox", "Firefox"))):
        super().__init__()
        self.setObjectName("segment")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(3, 3, 3, 3)
        layout.setSpacing(1)
        group = QButtonGroup(self)
        self.options = {}
        for key, label in choices:
            item = button(label, "segmentOption")
            item.setCheckable(True)
            item.clicked.connect(lambda checked, value=key: self.changed.emit(value))
            layout.addWidget(item, 1)
            group.addButton(item)
            self.options[key] = item
        self.select(choices[0][0])
        self.setFixedHeight(36)

    def select(self, key):
        self.options[key].setChecked(True)

    @property
    def selected(self):
        return next(key for key, item in self.options.items() if item.isChecked())


class HudPill(QWidget):
    def __init__(self, parent=None, announcer: StatusAnnouncer | None = None):
        super().__init__(parent)
        self.setFixedHeight(HUD_HEIGHT)
        self._drag_offset = None
        self._announcer = announcer
        self._last_announced_status = None
        row = QHBoxLayout(self)
        row.setContentsMargins(11, 0, 12, 0)
        row.setSpacing(0)
        self.close_dot = _WindowDot(True)
        self.minimize_dot = _WindowDot(False)
        self.close_dot.clicked.connect(lambda: self.window().close())
        self.minimize_dot.clicked.connect(lambda: self.window().showMinimized())
        row.addWidget(self.close_dot)
        row.addWidget(self.minimize_dot)
        row.addSpacing(10)
        self.readout = QWidget()
        self.readout.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        policy = self.readout.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.readout.setSizePolicy(policy)
        details = QHBoxLayout(self.readout)
        details.setContentsMargins(0, 0, 0, 0)
        details.setSpacing(8)
        self.orb = OrbWidget(size=20)
        self.status = QLabel(objectName="heading")
        self.keycap = QLabel(objectName="keycap")
        self.keycap.setFixedHeight(21)
        for widget in (self.orb, self.status, self.keycap):
            details.addWidget(widget)
        row.addWidget(self.readout)
        row.addSpacing(8)
        row.addStretch()
        self.start = button(
            "启动",
            "primary",
            "启动协作工作区",
            accessible_name="启动工作区",
            accessible_description="启动协作工作区",
        )
        self.takeover = button(
            "接管",
            "primary",
            "接管工作区",
            accessible_name="接管工作区",
            accessible_description="从智能体接管工作区控制权",
        )
        self.handback = button(
            "交还",
            "primary",
            "交还给智能体",
            accessible_name="交还给智能体",
            accessible_description="将工作区控制权交还给智能体",
        )
        self.stop = button(
            "急停",
            "stop",
            "Esc",
            accessible_name="急停",
            accessible_description="紧急停止工作区，快捷键 Esc",
        )
        self.pin = _Tool("pin", "窗口置顶 · 画中画")
        self.drawer = _Tool("drawer", "OS 透视")
        actions = QHBoxLayout()
        actions.setSpacing(6)
        row.addLayout(actions)
        self.buttons = (self.start, self.takeover, self.handback, self.stop, self.pin, self.drawer)
        for item in self.buttons:
            actions.addWidget(item)

        # Absolute child, above the status only. This works over opaque X11
        # children too: neither a native tool window nor a layout row is needed.
        self.notice = QLabel(self, objectName="notice")
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.notice.hide()
        self._expiry = QTimer(self, singleShot=True)
        self._expiry.timeout.connect(self.clear_notice)
        self.set_state(State.STOPPED, announce=False)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            move = getattr(self.window().windowHandle(), "startSystemMove", None)
            self._drag_offset = None
            if not move or not move():
                self._drag_offset = event.globalPosition().toPoint() - self.window().frameGeometry().topLeft()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.window().move(event.globalPosition().toPoint() - self._drag_offset)

    def mouseReleaseEvent(self, event):
        self._drag_offset = None

    def resizeEvent(self, event):
        self._position_notice()

    def _position_notice(self):
        if self.notice.isHidden():
            return
        left = self.readout.x()
        right = min(item.x() for item in self.buttons if not item.isHidden()) - 8
        metrics = self.notice.fontMetrics()
        text = " ".join(self.notice.toolTip().split())
        width = min(max(1, right - left), metrics.horizontalAdvance(text) + 30)
        self.notice.setText(metrics.elidedText(text, Qt.TextElideMode.ElideRight, max(0, width - 20)))
        self.notice.setGeometry(left, (self.height() - 30) // 2, width, 30)

    def notify(self, text, duration=TOAST_MS, *, assertive=True):
        unelided = " ".join(text.split())
        self.readout.hide()
        self.notice.setToolTip(text)
        self.notice.setAccessibleName(unelided)
        self.notice.show()
        self.notice.raise_()
        self._position_notice()
        self._expiry.start(duration)
        if self._announcer is not None and unelided:
            self._announcer.announce(unelided, assertive=assertive)

    def clear_notice(self):
        self._expiry.stop()
        self.notice.setAccessibleName("")
        self.notice.hide()
        if self.isEnabled():
            self.readout.show()

    def set_state(
        self,
        state,
        *,
        starting=False,
        stopping=False,
        taking=False,
        returning=False,
        can_start=True,
        cleanup_error="",
        announce=True,
    ):
        cleanup_failed = bool(cleanup_error)
        self.orb.set_state(State.AGENT_RUNNING if starting else state)
        label = STATES[state].label
        if stopping:
            label = "正在回收工作区…"
        elif cleanup_failed:
            label = "工作区清理失败"
        elif starting:
            label = "正在启动工作区…"
        elif taking and state in TAKEOVER_STATES:
            label = "正在交接…"
        elif returning and state == State.HUMAN_CONTROL:
            label = "正在交还控制权…"
        self.status.setText(label)
        stopped = state == State.STOPPED and not starting and not stopping
        self.start.setVisible(stopped and not cleanup_failed)
        self.start.setEnabled(can_start)
        self.start.setAccessibleName("启动工作区")
        if cleanup_failed:
            self.start.setAccessibleDescription(f"工作区清理失败，请先重试清理：{cleanup_error}")
        elif starting:
            self.start.setAccessibleDescription("正在启动工作区")
        elif stopping:
            self.start.setAccessibleDescription("正在回收工作区")
        elif not stopped:
            self.start.setAccessibleDescription(f"工作区已运行（{label}）")
        elif can_start:
            self.start.setAccessibleDescription("启动协作工作区")
        else:
            self.start.setAccessibleDescription("当前不可启动工作区")

        self.takeover.setVisible(state in TAKEOVER_STATES and not (taking or starting or stopping))
        self.takeover.setAccessibleName("接管工作区")
        self.takeover.setAccessibleDescription(
            "正在交接控制权" if taking else "从智能体接管工作区控制权"
        )

        self.handback.setVisible(state == State.HUMAN_CONTROL and not stopping)
        self.handback.setEnabled(not returning)
        self.handback.setAccessibleName("交还给智能体")
        self.handback.setAccessibleDescription(
            "正在交还控制权给智能体" if returning else "将工作区控制权交还给智能体"
        )

        self.stop.setVisible(not stopped or cleanup_failed)
        self.stop.setText("重试清理" if cleanup_failed else "急停")
        self.stop.setEnabled(not stopping)
        shortcut = "Ctrl+Shift+Esc" if state == State.HUMAN_CONTROL else "Esc"
        self.stop.setToolTip(f"重试清理\n{cleanup_error}" if cleanup_failed else shortcut)
        if cleanup_failed:
            self.stop.setAccessibleName("重试清理")
            self.stop.setAccessibleDescription(f"重试清理工作区进程：{cleanup_error}")
        else:
            self.stop.setAccessibleName("急停")
            self.stop.setAccessibleDescription(
                "正在回收工作区" if stopping else f"紧急停止工作区，快捷键 {shortcut}"
            )

        self.keycap.setText("Ctrl+Shift+Esc" if state == State.HUMAN_CONTROL else "Esc 急停")
        self.keycap.setVisible(not stopped and not stopping)
        self.layout().activate()
        self._position_notice()

        status_key = (state, label, cleanup_error)
        if status_key != self._last_announced_status:
            self._last_announced_status = status_key
            if announce and self._announcer is not None:
                if cleanup_failed:
                    self._announcer.announce(f"工作区清理失败：{cleanup_error}", assertive=True)
                else:
                    self._announcer.announce(label, assertive=False)
