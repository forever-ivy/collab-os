"""Fixed physical Xephyr surface, clipped in Qt logical coordinates."""

from __future__ import annotations

from dataclasses import dataclass
from importlib.util import find_spec
from math import ceil, isfinite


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
    from PySide6.QtCore import QEvent, QPoint, QRect, Qt, Signal
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import (
        QFrame,
        QLabel,
        QScrollArea,
        QStackedLayout,
        QVBoxLayout,
        QWidget,
    )

    from collab_os.models import ControlState as State

    from .hud import Segment, button
    from .orb_widget import OrbWidget
    from .x11_host import HostError, X11Host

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
            welcome = QWidget()
            center = QVBoxLayout(welcome)
            center.setAlignment(Qt.AlignmentFlag.AlignCenter)
            card = QFrame(objectName="welcome")
            card.setMinimumWidth(336)
            layout = QVBoxLayout(card)
            layout.setContentsMargins(32, 16, 32, 32)
            layout.setSpacing(12)
            self.orb = OrbWidget(size=96)
            self.orb.set_state(State.AGENT_RUNNING)
            self.apps = Segment()
            self.start = button("启动工作区", "primary")
            self.start.setFixedSize(206, 38)
            self.caption = QLabel("选择应用，开启人机协作", objectName="muted")
            for item in (
                self.orb,
                QLabel("协作工作区", objectName="headline"),
                self.caption,
                self.apps,
                self.start,
            ):
                if item is self.apps:
                    layout.addSpacing(9)
                layout.addWidget(item, 0, Qt.AlignmentFlag.AlignHCenter)
            center.addWidget(card)
            self.pages.addWidget(welcome)

            self.scroll = QScrollArea()
            self.scroll.setWidgetResizable(False)
            self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.scroll.setFrameShape(QFrame.Shape.NoFrame)
            self.scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.surface = QWidget()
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
            self.pages.setCurrentWidget(self.scroll)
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

        def release_host(self) -> None:
            self.parent_xid = self.workspace_id = None
            self.host.release()
            self.blocked = True
            self.pages.setCurrentIndex(0)
