"""Read-only state, managed process groups and bounded structured event stream."""

from __future__ import annotations

import time

from PySide6.QtCore import QEasingCurve, QRectF, QSize, Qt, QVariantAnimation, Signal
from PySide6.QtGui import (
    QAccessible,
    QAccessibleEvent,
    QColor,
    QPainter,
    QPen,
    QTextCharFormat,
    QTextCursor,
    QTextOption,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from collab_os.models import ControlState as State

from .a11y import bind_label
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


def _event_badge(phase: str) -> tuple[str, str]:
    if phase in BLOCKED:
        return "拦截", RED
    if phase == "failed":
        return "故障", "#FFB14C"
    if phase == "done":
        return "完成", "#53D99A"
    return "事件", BLUE


class _Flow(QWidget):
    """A compact state rail. The line below it records the actual transition."""

    stages = (State.STOPPED, State.IDLE, State.AGENT_RUNNING, State.HANDOFF_PENDING, State.HUMAN_CONTROL)

    def __init__(self):
        super().__init__()
        self.state = State.STOPPED
        self.setFixedHeight(42)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setAccessibleName("控制权流转状态轨")
        self.set_state(State.STOPPED, notify=False)

    def set_state(self, state: State, *, notify: bool = True) -> None:
        self.state = state
        appearance = STATES[state]
        index = self.stages.index(state) + 1
        description = f"当前阶段：{appearance.label}（{appearance.short}，第 {index}/{len(self.stages)} 阶段）"
        self.setAccessibleDescription(description)
        self.setToolTip(description)
        self.update()
        if notify:
            QAccessible.updateAccessibility(QAccessibleEvent(self, QAccessible.Event.DescriptionChanged))

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.hasFocus():
                p.setPen(QPen(QColor(BLUE), 1.5))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRoundedRect(QRectF(1, 2, self.width() - 2, self.height() - 4), 10, 10)
            font = p.font()
            font.setPixelSize(12)
            p.setFont(font)
            sizes = [p.fontMetrics().horizontalAdvance(STATES[state].short) for state in self.stages]
            extra = (self.width() - sum(sizes) - 26) / len(sizes)
            left = 1
            for i, (state, width) in enumerate(zip(self.stages, sizes)):
                appearance = STATES[state]
                active = self.state == state
                rect = QRectF(left, 8, width + extra, 26)
                if i:
                    p.setPen(QPen(tint("#FFFFFF", 35), 1))
                    p.drawLine(int(left - 6), 21, int(left), 21)
                colour = appearance.colour if active else "#FFFFFF"
                p.setPen(QPen(tint(colour, 123 if active else 19), 1))
                p.setBrush(tint(colour, 52 if active else 7))
                p.drawRoundedRect(rect, 13, 13)
                p.setPen(QColor(TEXT if active else MUTED))
                p.drawText(rect, Qt.AlignmentFlag.AlignCenter, appearance.short)
                left = rect.right() + 6


class _EventDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(220, 76)

    def paint(self, painter, option, index):
        event = index.data(Qt.ItemDataRole.UserRole)
        badge, colour = _event_badge(event.phase)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(option.rect.topLeft())
        w = option.rect.width()
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        focused = bool(option.state & QStyle.StateFlag.State_HasFocus)
        if selected or focused:
            highlight = QRectF(1, 1, w - 2, option.rect.height() - 8)
            painter.setPen(QPen(QColor(BLUE), 1.5) if focused else QPen(tint(BLUE, 90), 1))
            painter.setBrush(tint(BLUE, 28 if selected else 14))
            painter.drawRoundedRect(highlight, 8, 8)
        painter.setPen(QColor(MUTED))
        painter.drawText(0, 14, index.data())
        area = QRectF(w - 47, 1, 46, 20)
        painter.setPen(QPen(tint(colour, 49), 1))
        painter.setBrush(tint(colour, 24))
        painter.drawRoundedRect(area, 10, 10)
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
        self.stack = QVBoxLayout(body)
        self.stack.setContentsMargins(2, 9, 10, 9)
        self.stack.setSpacing(9)
        scroll.setWidget(body)
        body.setAutoFillBackground(False)

        self._card_labels = {}
        self.gen = QLabel()
        self.gen.setStyleSheet(
            "color: #AACFFF; background: rgba(51,156,255,0.13); padding: 3px 9px; border-radius: 10px"
        )
        flow = self._card("控制权流转", self.gen)
        self.flow = _Flow()
        flow.addWidget(self.flow)
        self.transition = QLabel("等待工作区启动", objectName="muted")
        flow.addWidget(self.transition)
        ledger = self._card("共享状态账本")
        self.labels = {}
        self.values = {}
        for field in (*FIELDS, "MCP URL"):
            label = QLabel(field, objectName="muted")
            ledger.addWidget(label)
            value = _Value()
            bind_label(label, value)
            self.labels[field] = label
            self.values[field] = value
            ledger.addWidget(value)
        self.values["MCP URL"].display(mcp_url)

        self._process_rows = None
        self.processes = _Value()
        self._card("受管进程组", buddy=self.processes).addWidget(self.processes)
        self.set_processes([])
        self.missing = QLabel(objectName="muted")
        self.events = QListWidget()
        self.events.setFixedHeight(304)
        self.events.setItemDelegate(_EventDelegate(self.events))
        self.events.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.events.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self.events.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.events.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.events.setUniformItemSizes(True)
        stream = self._card("实时事件", self.missing, buddy=self.events)
        self.filter = Segment((("all", "全部"), ("blocked", "仅看拦截")))
        self.filter.changed.connect(self._filter)
        stream.addWidget(self.filter)
        stream.addWidget(self.events)
        self.stack.addStretch()

    def _card(self, name, badge=None, *, buddy=None):
        card = QFrame(objectName="card")
        self.stack.addWidget(card)
        column = QVBoxLayout(card)
        column.setContentsMargins(14, 13, 14, 13)
        column.setSpacing(6)
        header = QHBoxLayout()
        title = QLabel(name, objectName="heading")
        self._card_labels[name] = title
        if buddy is not None:
            bind_label(title, buddy)
        header.addWidget(title, 1)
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
            self.flow.set_state(state)
            self.transition.setText(f"最近迁移   {STATES[previous].short}  →  {STATES[state].short}")
        self.gen.setText(f"gen {snapshot['generation']}")
        for field in FIELDS:
            self.values[field].display(snapshot.get(field))

    def set_processes(self, records):
        # Keep selection intact across identical /proc snapshots.
        rows = tuple(
            (record.alive, record.role, record.exit_status, record.pid, record.ppid, record.pgid)
            for record in records
        )
        if rows == self._process_rows:
            return
        self._process_rows = rows
        if not rows:
            self.processes.display("暂无受管进程")
            return
        cursor = QTextCursor(self.processes.document())
        cursor.select(QTextCursor.SelectionType.Document)
        cursor.removeSelectedText()
        for index, (alive, role, code, pid, ppid, pgid) in enumerate(rows):
            lamp = QTextCharFormat()
            lamp.setForeground(QColor("#69DFA2" if alive else "#929CAD"))
            cursor.insertText(("\n\n" if index else "") + "●  ", lamp)
            status = "运行中" if alive else f"已退出 · exit {code if code is not None else '—'}"
            cursor.insertText(f"{role} · {status}\n", QTextCharFormat())
            detail = QTextCharFormat()
            detail.setForeground(QColor(MUTED))
            cursor.insertText(f"PID {pid}   PPID {ppid}   PGID {pgid}", detail)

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
            badge, _ = _event_badge(event.phase)
            reason = event.message or event.reason
            item = QListWidgetItem(f"{clock}   #{event.seq}   gen {event.generation}")
            item.setData(Qt.ItemDataRole.UserRole, event)
            item.setToolTip(f"{event.event} · {event.code}\n{reason}")
            accessible_parts = [badge, event.event, event.code]
            if reason:
                accessible_parts.append(reason)
            accessible_parts.append(f"{clock} #{event.seq} gen {event.generation}")
            item.setData(Qt.ItemDataRole.AccessibleTextRole, " · ".join(accessible_parts))
            item.setData(
                Qt.ItemDataRole.AccessibleDescriptionRole,
                f"类型 {badge}，事件 {event.event}，状态码 {event.code}"
                + (f"，原因 {reason}" if reason else "")
                + f"，时间 {clock}，序号 #{event.seq}，代次 gen {event.generation}",
            )
            self.events.addItem(item)
            item.setHidden(self.filter.selected == "blocked" and event.phase not in BLOCKED)
            if self.events.count() > CAPACITY:
                self.events.takeItem(0)
        if tail:
            self.events.scrollToBottom()
