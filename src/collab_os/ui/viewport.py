"""Fixed physical Xephyr surface, clipped in Qt logical coordinates."""

from __future__ import annotations

from dataclasses import dataclass
from importlib.util import find_spec
from math import ceil, isfinite

from .theme import GUTTER, HUD_HEIGHT, SHADOW


@dataclass(frozen=True, slots=True)
class ViewportTransform:
    source_width: int
    source_height: int
    content_x: float
    content_y: float
    content_width: float
    content_height: float

    def __post_init__(self):
        if any(type(n) is not int or n <= 0 for n in (self.source_width, self.source_height)):
            raise ValueError("无效的工作区分辨率")
        if (
            not all(map(isfinite, (self.content_x, self.content_y, self.content_width, self.content_height)))
            or self.content_width <= 0
            or self.content_height <= 0
        ):
            raise ValueError("无效的画面区域")

    @classmethod
    def from_dpr(cls, width, height, dpr, *, scroll_x=0, scroll_y=0):
        if not isfinite(dpr) or dpr <= 0:
            raise ValueError("无效的设备像素比")
        return cls(width, height, -scroll_x, -scroll_y, width / dpr, height / dpr)

    @property
    def logical_size(self) -> tuple[int, int]:
        # Reserve the last partial logical pixel. Never resize the X11 child.
        return ceil(self.content_width), ceil(self.content_height)

    def window_size(self, *, glass: bool) -> tuple[int, int]:
        """Exact fit for an unscrolled native surface and a single title row."""
        width, height = self.logical_size
        margin = 2 * (GUTTER + (SHADOW if glass else 0))
        return width + margin, height + margin + HUD_HEIGHT

    def map_point(self, x: int, y: int) -> tuple[float, float]:
        if (
            type(x) is not int
            or type(y) is not int
            or not 0 <= x < self.source_width
            or not 0 <= y < self.source_height
        ):
            raise ValueError("坐标超出工作区")
        return self.project(x, y)

    def project(self, x: float, y: float) -> tuple[float, float]:
        """Map interpolated cursor coordinates without quantizing the animation."""
        return (
            self.content_x + (x + 0.5) * self.content_width / self.source_width,
            self.content_y + (y + 0.5) * self.content_height / self.source_height,
        )

    def visible_point(self, x: int, y: int, width: float, height: float):
        px, py = self.map_point(x, y)
        if 0 <= px < width and 0 <= py < height:
            return px, py
        return None


# Keep the transform usable by core-only installations.
if find_spec("PySide6") is not None:
    from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, Qt, Signal
    from PySide6.QtGui import QColor, QGuiApplication, QPainter, QRadialGradient
    from PySide6.QtWidgets import (
        QFrame,
        QLabel,
        QScrollArea,
        QSizePolicy,
        QStackedLayout,
        QVBoxLayout,
        QWidget,
    )

    from collab_os.models import ControlState as State

    from .hud import Segment, button
    from .orb_widget import OrbWidget
    from .x11_host import HostError, X11Host

    class _Backdrop(QWidget):
        def paintEvent(self, event):
            with QPainter(self) as painter:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                rect = QRectF(self.rect())
                glow = QRadialGradient(rect.center(), max(rect.width(), rect.height()) * 0.64)
                glow.setColorAt(0, QColor("#142339"))
                glow.setColorAt(0.48, QColor("#101925"))
                glow.setColorAt(1, QColor("#0B0E14"))
                painter.setBrush(glow)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawRoundedRect(rect, 12, 12)

    class _ViewportScrollArea(QScrollArea):
        def keyPressEvent(self, event):
            key = event.key()
            if key in (Qt.Key.Key_Home, Qt.Key.Key_End):
                vbar = self.verticalScrollBar()
                hbar = self.horizontalScrollBar()
                if key == Qt.Key.Key_Home:
                    if vbar.maximum() > vbar.minimum():
                        vbar.setValue(vbar.minimum())
                    if hbar.maximum() > hbar.minimum() and (
                        vbar.maximum() == vbar.minimum() or event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                    ):
                        hbar.setValue(hbar.minimum())
                else:
                    if vbar.maximum() > vbar.minimum():
                        vbar.setValue(vbar.maximum())
                    if hbar.maximum() > hbar.minimum() and (
                        vbar.maximum() == vbar.minimum() or event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                    ):
                        hbar.setValue(hbar.maximum())
                event.accept()
                return
            super().keyPressEvent(event)

    class NativeViewport(QWidget):
        geometryChanged = Signal()
        parentInvalidated = Signal()
        takeoverRequested = Signal(str)

        def __init__(self, host: X11Host, parent=None):
            super().__init__(parent)
            self.host = host
            self.parent_xid = None
            self.workspace_id = None
            self.blocked = True
            self.invalid = False
            self.resolution = (1024, 680)
            self.pages = QStackedLayout(self)
            self.welcome = _Backdrop()
            center = QVBoxLayout(self.welcome)
            center.setContentsMargins(12, 10, 12, 10)
            center.setSpacing(0)
            center.addStretch()
            self.orb = OrbWidget(size=54)
            self.orb.set_state(State.AGENT_RUNNING)
            self.apps = Segment()
            self.apps.setFixedWidth(206)
            self.start = button("启动工作区", "primary")
            self.start.setFixedSize(206, 38)
            self.start.setStyleSheet("border-radius: 19px; font-size: 14px")
            self.caption = QLabel("独立 Linux 虚拟桌面 · 随时点击画面接管或按 Esc 急停", objectName="muted")
            for gap, item in (
                (0, self.orb),
                (6, QLabel("Collab OS", objectName="headline")),
                (5, self.caption),
                (22, self.apps),
                (12, self.start),
            ):
                center.addSpacing(gap)
                center.addWidget(item, 0, Qt.AlignmentFlag.AlignHCenter)
            self.error = QLabel(objectName="launchError")
            self.error.setTextFormat(Qt.TextFormat.PlainText)
            self.error.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.error.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.error.setMaximumWidth(460)
            self.error.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            self.error.hide()
            center.addSpacing(12)
            center.addWidget(self.error, 0, Qt.AlignmentFlag.AlignHCenter)
            center.addStretch()
            self.pages.addWidget(self.welcome)

            self.loading = _Backdrop()
            loading = QVBoxLayout(self.loading)
            loading.setSpacing(16)
            loading.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.loading_orb = OrbWidget(size=64)
            self.loading_orb.set_state(State.AGENT_RUNNING)
            loading.addWidget(self.loading_orb, 0, Qt.AlignmentFlag.AlignHCenter)
            loading.addWidget(QLabel("正在初始化独立工作区与安全门禁…", objectName="heading"))
            self.pages.addWidget(self.loading)

            self.scroll = _ViewportScrollArea()
            self.scroll.setWidgetResizable(False)
            self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.scroll.setFrameShape(QFrame.Shape.NoFrame)
            self.scroll.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            self.scroll.setAccessibleName("工作区视口")
            self.surface = QWidget()
            self.surface.setStyleSheet("background: #0B0E14")
            self.surface.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
            self.surface.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.scroll.setWidget(self.surface)
            self.pages.addWidget(self.scroll)
            self.surface.installEventFilter(self)
            self.scroll.viewport().installEventFilter(self)
            for bar in (self.scroll.horizontalScrollBar(), self.scroll.verticalScrollBar()):
                bar.valueChanged.connect(lambda _value: self.geometryChanged.emit())
            host.invalidated.connect(self.invalidate)
            host.clicked.connect(self._click)

        def _click(self):
            if self.blocked and not self.invalid and self.workspace_id:
                self.takeoverRequested.emit("viewport_click")

        def invalidate(self):
            if self.parent_xid and not self.invalid:
                self.invalid = True
                self.surface.hide()
                self.parentInvalidated.emit()

        def eventFilter(self, obj, event):
            kind = event.type()
            if obj == self.surface and kind == QEvent.Type.WinIdChange:
                self.invalidate()
            if kind in (
                QEvent.Type.Resize,
                QEvent.Type.Move,
                QEvent.Type.Show,
                QEvent.Type.Hide,
                QEvent.Type.DevicePixelRatioChange,
                QEvent.Type.WinIdChange,
            ):
                self.geometryChanged.emit()
            return False

        def sync_size(self):
            logical = ViewportTransform.from_dpr(*self.resolution, self.surface.devicePixelRatioF())
            self.surface.setFixedSize(*logical.logical_size)

        def prepare_host(self, width: int, height: int) -> int:
            if self.parent_xid or not (0 < width <= 65535 and 0 < height <= 65535):
                raise HostError("工作区尺寸无效或原生父窗仍在使用")
            self.resolution = width, height
            self.invalid = False
            self.error.hide()
            self.start.setText("启动工作区")
            self.pages.setCurrentWidget(self.loading)
            # Keep the XID alive underneath the hidden scroll page until attach.
            self.surface.show()
            self.sync_size()
            self.pages.activate()
            xid = int(self.surface.winId())
            # Flush Qt's separate XCB connection before Xlib accesses its XID.
            QGuiApplication.sync()
            try:
                self.parent_xid = self.host.prepare(xid, width, height)
                self.blocked = True
                return self.parent_xid
            except Exception:
                self.release_host()
                raise

        def bind_workspace(self, handle) -> None:
            if (
                self.invalid
                or not self.parent_xid
                or handle.parent_xid != self.parent_xid
                or self.resolution != (handle.screen_width, handle.screen_height)
            ):
                raise HostError("嵌入父窗或工作区分辨率不匹配，已请求急停")
            self.workspace_id = handle.workspace_id
            self.pages.setCurrentWidget(self.scroll)
            self.geometryChanged.emit()

        def set_input_blocked(self, blocked: bool) -> None:
            if self.parent_xid and not self.invalid and self.blocked != blocked:
                self.host.block(blocked)
                self.blocked = blocked or self.invalid

        def focus_workspace(self) -> bool:
            return bool(
                self.workspace_id
                and not self.blocked
                and not self.invalid
                and self.window().isActiveWindow()
                and self.host.focus_workspace(*self.resolution)
            )

        def focus_controller(self) -> None:
            if self.parent_xid and not self.invalid and self.window().isActiveWindow():
                self.setFocus(Qt.FocusReason.OtherFocusReason)
                if not self.host.focus_controller():
                    self.invalidate()

        def global_content_rect(self) -> QRect:
            if not self.parent_xid or self.invalid or not self.surface.isVisible():
                return QRect()
            clip = self.scroll.viewport()
            return QRect(self.surface.mapToGlobal(QPoint()), self.surface.size()).intersected(
                QRect(clip.mapToGlobal(QPoint()), clip.size())
            )

        def transform(self, rect: QRect) -> ViewportTransform:
            offset = rect.topLeft() - self.surface.mapToGlobal(QPoint())
            return ViewportTransform.from_dpr(
                *self.resolution, self.surface.devicePixelRatioF(), scroll_x=offset.x(), scroll_y=offset.y()
            )

        def show_error(self, text):
            self.pages.setCurrentWidget(self.welcome)
            self.start.setText("重试启动工作区")
            self.error.setToolTip(text)
            self.error.setText(
                self.error.fontMetrics().elidedText(
                    "启动失败 · " + " ".join(text.split()), Qt.TextElideMode.ElideRight, 416
                )
            )
            self.error.show()

        def release_host(self) -> None:
            self.parent_xid = self.workspace_id = None
            self.host.release()
            self.blocked = True
            self.pages.setCurrentWidget(self.welcome)
