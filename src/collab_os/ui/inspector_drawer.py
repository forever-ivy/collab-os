"""Read-only state, managed process groups and bounded structured event stream."""

from __future__ import annotations

import time

from PySide6.QtCore import QEasingCurve, QRectF, QSize, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QTextOption
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QSizePolicy,
    QStyledItemDelegate,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from collab_os.models import ControlState as State

from .hud import Segment
from .orb_widget import tint
from .theme import BLUE, DRAWER_WIDTH, MUTED, RED, STATES, TEXT

BLOCKED = {"rejected", "discarded"}
FIELDS = (
    "workspace_id",
    "display",
    "generation",
    "latest_view_id",
    "view_consumed",
    "must_observe",
    "inflight_op_id",
    "last_reject_reason",
    "stop_reason",
    "screen_size",
)
CAPACITY = 500


class _Value(QTextEdit):
    """Plain selectable text with no internal scroll or elision, even for unbroken IDs."""

    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAnywhere)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setStyleSheet("font: 12px 'DejaVu Sans Mono', 'Menlo', monospace; color: #DFE9FC")
        self.document().setDocumentMargin(0)
        self.document().documentLayout().documentSizeChanged.connect(self._fit)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(18)

    def _fit(self, size):
        self.setFixedHeight(max(18, int(size.height()) + 3))

    def display(self, value):
        text = "—" if value is None or value == "" else str(value)
        if self.toPlainText() != text:
            self.setPlainText(text)

    def wheelEvent(self, event):
        event.ignore()


class _Flow(QWidget):
    """Two entry points to takeover, a return path, and an independent stop node."""

    def __init__(self):
        super().__init__()
        self.state = State.STOPPED
        self.setFixedHeight(127)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            w = self.width()
            nodes = {
                State.IDLE: QRectF(1, 3, 65, 26),
                State.AGENT_RUNNING: QRectF(w - 106, 3, 82, 26),
                State.HANDOFF_PENDING: QRectF(w / 2 - 40, 49, 80, 26),
                State.HUMAN_CONTROL: QRectF(w / 2 - 40, 97, 80, 26),
                State.STOPPED: QRectF(1, 97, 61, 26),
            }
            painter.setPen(QPen(QColor("#566275"), 1.3))
            painter.drawLine(35, 28, w // 2 - 24, 50)
            painter.drawLine(w - 66, 28, w // 2 + 24, 50)
            painter.drawLine(w // 2, 75, w // 2, 97)
            painter.drawLine(w // 2 + 40, 110, w - 9, 110)
            painter.drawLine(w - 9, 110, w - 9, 16)
            painter.drawLine(w - 9, 16, w - 24, 16)
            painter.drawLine(w - 24, 16, w - 19, 12)
            painter.drawLine(w - 24, 16, w - 19, 20)
            painter.setPen(QColor(MUTED))
            painter.drawText(QRectF(66, 3, w - 172, 26), Qt.AlignmentFlag.AlignCenter, "观察 →")
            painter.drawText(w // 2 + 7, 91, "↓")
            painter.drawText(w - 47, 102, "交还")
            painter.drawText(6, 89, "急停 ↓")
            for state, rect in nodes.items():
                colour = STATES[state].colour
                active = self.state == state
                painter.setPen(QPen(tint(colour, 230 if active else 65), 1))
                painter.setBrush(tint(colour, 55 if active else 12))
                painter.drawRoundedRect(rect, 10, 10)
                painter.setPen(QColor(TEXT if active else MUTED))
                painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, STATES[state].short)


class _EventDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(220, 76)

    def paint(self, painter, option, index):
        event = index.data(Qt.ItemDataRole.UserRole)
        if event.phase in BLOCKED:
            badge, colour = "拦截", RED
        elif event.phase == "failed":
            badge, colour = "故障", "#FFB14C"
        elif event.phase == "done":
            badge, colour = "完成", "#53D99A"
        else:
            badge, colour = "事件", BLUE
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(option.rect.topLeft())
        w = option.rect.width()
        painter.setPen(QColor(MUTED))
        painter.drawText(0, 14, index.data())
        area = QRectF(w - 47, 0, 46, 21)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(tint(colour, 32))
        painter.drawRoundedRect(area, 8, 8)
        painter.setPen(QColor(colour))
        painter.drawText(area, Qt.AlignmentFlag.AlignCenter, badge)
        painter.setPen(QColor(TEXT))
        painter.drawText(0, 37, event.event)
        painter.setPen(QColor(colour))
        detail = f"{event.code}  {event.message or event.reason}"
        painter.drawText(0, 58, painter.fontMetrics().elidedText(detail, Qt.TextElideMode.ElideRight, w))
        painter.setPen(QColor("#2A2E37"))
        painter.drawLine(0, 69, w, 69)
        painter.restore()


class InspectorDrawer(QWidget):
    widthChanged = Signal(int)

    def __init__(self, mcp_url, parent=None):
        super().__init__(parent)
        self.expanded = False
        self.dropped = 0
        self._last_seq = -1
        self.setFixedWidth(0)
        self.hide()
        self.animation = QVariantAnimation(self, duration=220)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.valueChanged.connect(self._width)
        self.animation.finished.connect(self._settled)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setFixedWidth(DRAWER_WIDTH)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer.addWidget(scroll)
        body = QWidget()
        body.setStyleSheet("QWidget#drawerBody { background: #0E1014; }")
        body.setObjectName("drawerBody")
        self.stack = QVBoxLayout(body)
        self.stack.setContentsMargins(8, 0, 4, 0)
        self.stack.setSpacing(9)
        scroll.setWidget(body)

        self.gen = QLabel()
        self.gen.setStyleSheet("color: #94CBFF; background: #1D334D; padding: 3px 9px; border-radius: 9px")
        flow = self._card("控制权流转", self.gen)
        self.flow = _Flow()
        flow.addWidget(self.flow)
        self.transition = QLabel("等待工作区启动", objectName="muted")
        flow.addWidget(self.transition)
        ledger = self._card("共享状态账本")
        self.values = {}
        for field in (*FIELDS, "MCP URL"):
            ledger.addWidget(QLabel(field, objectName="muted"))
            self.values[field] = _Value()
            ledger.addWidget(self.values[field])
        self.values["MCP URL"].display(mcp_url)

        self.processes = _Value()
        self._card("受管进程组").addWidget(self.processes)
        self.set_processes([])
        self.missing = QLabel(objectName="muted")
        stream = self._card("实时事件", self.missing)
        self.filter = Segment((("all", "全部"), ("blocked", "仅看拦截")))
        self.filter.changed.connect(self._filter)
        stream.addWidget(self.filter)
        self.events = QListWidget()
        self.events.setFixedHeight(304)
        self.events.setItemDelegate(_EventDelegate(self.events))
        self.events.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.events.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.events.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.events.setUniformItemSizes(True)
        stream.addWidget(self.events)
        self.stack.addStretch()

    def _card(self, name, badge=None):
        card = QFrame(objectName="card")
        self.stack.addWidget(card)
        column = QVBoxLayout(card)
        column.setContentsMargins(14, 13, 14, 13)
        column.setSpacing(6)
        header = QHBoxLayout()
        header.addWidget(QLabel(name, objectName="heading"), 1)
        if badge:
            header.addWidget(badge)
        column.addLayout(header)
        return column

    def _width(self, width):
        self.setFixedWidth(width)
        self.widthChanged.emit(width)

    def _settled(self):
        if not self.expanded:
            self.hide()

    def set_expanded(self, expanded: bool):
        if self.expanded == expanded:
            return
        self.expanded = expanded
        self.animation.stop()
        self.show()
        self.animation.setStartValue(self.width())
        self.animation.setEndValue(DRAWER_WIDTH if expanded else 0)
        self.animation.start()

    def set_snapshot(self, snapshot):
        state = State(snapshot["state"])
        if state != self.flow.state:
            previous = self.flow.state
            self.flow.state = state
            self.flow.update()
            self.transition.setText(f"最近迁移   {STATES[previous].short}  →  {STATES[state].short}")
        self.gen.setText(f"gen {snapshot['generation']}")
        for field in FIELDS:
            self.values[field].display(snapshot.get(field))

    def set_processes(self, records):
        lines = []
        for record in records:
            status = "运行中" if record.alive else "已退出"
            lines.append(
                f"{record.role} · {status} · exit {record.exit_status if record.exit_status is not None else '—'}"
                f"\nPID {record.pid}   PPID {record.ppid}   PGID {record.pgid}"
            )
        self.processes.display("\n\n".join(lines) or "暂无受管进程")

    def _filter(self, key):
        for i in range(self.events.count()):
            item = self.events.item(i)
            event = item.data(Qt.ItemDataRole.UserRole)
            item.setHidden(key == "blocked" and event.phase not in BLOCKED)

    def append_events(self, events, dropped=0):
        self.dropped += dropped
        self.missing.setText(f"漏失 {self.dropped}" if self.dropped else "")
        bar = self.events.verticalScrollBar()
        tail = bar.value() == bar.maximum()
        for event in sorted(events, key=lambda e: e.seq):
            if event.seq <= self._last_seq:
                continue
            self._last_seq = event.seq
            timestamp = time.time() - time.monotonic() + event.monotonic_ts
            clock = time.strftime("%H:%M:%S", time.localtime(timestamp))
            item = QListWidgetItem(f"{clock}   #{event.seq}   gen {event.generation}")
            item.setData(Qt.ItemDataRole.UserRole, event)
            item.setToolTip(f"{event.event} · {event.code}\n{event.message or event.reason}")
            self.events.addItem(item)
            item.setHidden(self.filter.selected == "blocked" and event.phase not in BLOCKED)
            if self.events.count() > CAPACITY:
                self.events.takeItem(0)
        if tail:
            self.events.scrollToBottom()
