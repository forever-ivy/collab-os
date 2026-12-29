"""Compact controller, also visible when overlay compositing is unavailable."""

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from collab_os.models import ControlState as State

from .orb_widget import OrbWidget
from .theme import STATES, TAKEOVER_STATES, TEXT, TOAST_MS


def button(label, style="", tip=""):
    item = QPushButton(label)
    item.setObjectName(style)
    item.setFixedHeight(32)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    if tip:
        item.setToolTip(tip)
        item.setAccessibleName(tip)
    return item


def tool_button(name, tip):
    item = button("", "icon", tip)
    item.setFixedWidth(34)
    item.setCheckable(True)
    image = QPixmap(48, 48)
    image.setDevicePixelRatio(2)
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as p:
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(
            QPen(QColor(TEXT), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        )
        if name == "pin":
            p.translate(12, 12)
            p.rotate(35)
            p.drawPolygon(
                QPolygonF(
                    [
                        QPointF(x, y)
                        for x, y in [(-4, -8), (4, -8), (3, -6), (3, -1), (6, 2), (-6, 2), (-3, -1), (-3, -6)]
                    ]
                )
            )
            p.drawLine(0, 2, 0, 9)
        else:
            p.drawRoundedRect(QRectF(3, 4, 18, 16), 3, 3)
            p.drawLine(14, 4, 14, 20)
            p.drawLine(6, 9, 10, 9)
            p.drawLine(6, 12, 9, 12)
    item.setIcon(QIcon(image))
    item.setIconSize(QSize(21, 21))
    return item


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
            item.setFixedHeight(28)
            item.clicked.connect(lambda checked, value=key: self.changed.emit(value))
            layout.addWidget(item)
            group.addButton(item)
            self.options[key] = item
        self.select(choices[0][0])
        self.setFixedHeight(34)

    def select(self, key):
        self.options[key].setChecked(True)

    @property
    def selected(self):
        return next(key for key, item in self.options.items() if item.isChecked())


class HudPill(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(6)
        pill = QFrame(objectName="hud")
        pill.setFixedHeight(58)
        column.addWidget(pill)
        row = QHBoxLayout(pill)
        row.setContentsMargins(7, 5, 12, 5)
        row.setSpacing(6)
        self.orb = OrbWidget()
        self.status = QLabel(objectName="heading")
        self.apps = Segment()
        self.start = button("启动", "primary")
        self.takeover = button("接管", "primary", "接管工作区")
        self.handback = button("交还", "primary", "交还给智能体")
        self.stop = button("急停", "stop")
        self.pin = tool_button("pin", "窗口置顶 · 画中画")
        self.drawer = tool_button("drawer", "OS 透视")
        row.addWidget(self.orb)
        row.addWidget(self.status, 1)
        for item in (self.apps, self.start, self.takeover, self.handback, self.stop):
            row.addWidget(item)
        divider = QFrame()
        divider.setFixedSize(1, 20)
        divider.setStyleSheet("background: #343943; margin: 0;")
        row.addSpacing(3)
        row.addWidget(divider)
        row.addWidget(self.pin)
        row.addWidget(self.drawer)
        self.toast = QLabel(objectName="toast")
        self.toast.setTextFormat(Qt.TextFormat.PlainText)
        self.toast.setWordWrap(True)
        self.toast.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.toast.hide()
        column.addWidget(self.toast)
        self._expiry = QTimer(self, singleShot=True)
        self._expiry.timeout.connect(self.toast.hide)
        self.set_state(State.STOPPED)

    def notify(self, text, duration=TOAST_MS):
        self.toast.setText(text)
        self.toast.show()
        self._expiry.start(duration)

    def set_state(
        self, state, *, starting=False, stopping=False, taking=False, returning=False, can_start=True
    ):
        self.orb.set_state(state)
        label = STATES[state].label
        if stopping:
            label = "正在回收工作区…"
        elif starting:
            label = "正在启动工作区…"
        elif taking and state in TAKEOVER_STATES:
            label = "正在交接…"
        elif returning and state == State.HUMAN_CONTROL:
            label = "正在交还控制权…"
        self.status.setText(label)
        stopped = state == State.STOPPED and not starting and not stopping
        for item in (self.apps, self.start):
            item.setVisible(stopped)
            item.setEnabled(can_start)
        self.takeover.setVisible(state in TAKEOVER_STATES and not (taking or starting or stopping))
        self.handback.setVisible(state == State.HUMAN_CONTROL and not stopping)
        self.handback.setEnabled(not returning)
        self.stop.setVisible(not stopped)
        self.stop.setEnabled(not stopping)
        self.stop.setToolTip("Ctrl+Shift+Esc" if state == State.HUMAN_CONTROL else "Esc")
