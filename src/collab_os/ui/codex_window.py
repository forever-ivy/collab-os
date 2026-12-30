"""Public GUI entry point and lifetime owner of both native and Qt surfaces."""

from __future__ import annotations

import sys
import threading
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import (
    QAction,
    QColor,
    QGuiApplication,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QMainWindow,
    QMenu,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from collab_os.models import ControlState as State
from collab_os.models import WorkspaceConfig

from .controller import UiController, UiEventBatchLike
from .hud import HudPill
from .inspector_drawer import BLOCKED, InspectorDrawer
from .orb_widget import GlowFrame
from .overlay import ViewportOverlayWindow
from .theme import CANVAS, GUTTER, SHADOW, STYLE, TAKEOVER_STATES, guard_message
from .viewport import NativeViewport, ViewportTransform
from .x11_host import HostError, X11Host

if TYPE_CHECKING:
    from collab_os.arbiter import ControlArbiter
    from collab_os.workspace import WorkspaceManager


RESIZE_MARGIN = 8
MOVE_STEP = 48
RESIZE_STEP = 64
RESIZE_CURSORS = {
    Qt.Edge.LeftEdge: Qt.CursorShape.SizeHorCursor,
    Qt.Edge.RightEdge: Qt.CursorShape.SizeHorCursor,
    Qt.Edge.TopEdge: Qt.CursorShape.SizeVerCursor,
    Qt.Edge.BottomEdge: Qt.CursorShape.SizeVerCursor,
    Qt.Edge.TopEdge | Qt.Edge.LeftEdge: Qt.CursorShape.SizeFDiagCursor,
    Qt.Edge.BottomEdge | Qt.Edge.RightEdge: Qt.CursorShape.SizeFDiagCursor,
    Qt.Edge.TopEdge | Qt.Edge.RightEdge: Qt.CursorShape.SizeBDiagCursor,
    Qt.Edge.BottomEdge | Qt.Edge.LeftEdge: Qt.CursorShape.SizeBDiagCursor,
}


class _GlassShell(QWidget):
    def __init__(self, glass):
        super().__init__()
        self.glass = glass

    def paintEvent(self, event):
        with QPainter(self) as p:
            if not self.glass:
                # Also cover the former shadow ring if the compositor exits.
                # Changing the native visual here would destroy the parent XID.
                p.fillRect(self.rect(), QColor(CANVAS))
                return
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(SHADOW, SHADOW, -SHADOW, -SHADOW)
            if not rect.adjusted(20, 20, -20, -20).contains(QRectF(event.rect())):
                # Exclude the face: stacking shadow layers underneath the glass
                # would darken the tint and make it almost opaque.
                p.save()
                ring = QPainterPath()
                ring.addRect(QRectF(self.rect()))
                ring.addRoundedRect(rect, 20, 20)
                p.setClipPath(ring)
                p.setPen(Qt.PenStyle.NoPen)
                for spread in range(SHADOW, 0, -1):
                    p.setBrush(QColor(0, 0, 0, round(22 * (1 - spread / (SHADOW + 1)) ** 2)))
                    bounds = rect.adjusted(-spread, -spread, spread, spread)
                    p.drawRoundedRect(bounds, 20 + spread, 20 + spread)
                p.restore()
            edge = QLinearGradient(rect.topLeft(), rect.bottomLeft())
            edge.setColorAt(0, QColor(255, 255, 255, 46))
            edge.setColorAt(1, QColor(255, 255, 255, 10))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(16, 18, 24, 242))
            p.drawRoundedRect(rect, 20, 20)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(edge, 1))
            p.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 20, 20)


class CodexWindow(QMainWindow):
    def __init__(
        self,
        *,
        config: WorkspaceConfig,
        workspace_manager: WorkspaceManager,
        arbiter: ControlArbiter,
        mcp_url: str,
        always_on_top: bool = False,
        overlay_enabled: bool = True,
        shutdown_event: threading.Event | None = None,
    ) -> None:
        super().__init__()
        self.config = config
        self.closing = self.released = False
        self._preparing = False
        self._top_xid = None
        self._grab_requested = False
        self._quitting = False
        self._cleanup_warning = None
        self._resize_drag = None
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self._snapshot = arbiter.snapshot()
        self._focus_tries = 0
        self._collapsed_width = None
        self.setWindowTitle("Collab OS · 协作工作区")
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint)
        self.setWindowFlag(Qt.WindowType.NoDropShadowWindowHint)
        if always_on_top:
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        self.setStyleSheet(STYLE)
        self.host = X11Host(self)
        composite = overlay_enabled and self.host.supports_overlay()
        glass = composite and QGuiApplication.platformName() == "xcb"
        shadow = SHADOW if glass else 0
        if glass:
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.controller = UiController(
            config=config, workspace_manager=workspace_manager, arbiter=arbiter, parent=self
        )
        shell = _GlassShell(glass)
        self.setCentralWidget(shell)
        column = QVBoxLayout(shell)
        column.setContentsMargins(shadow, shadow, shadow, shadow)
        column.setSpacing(0)
        self.hud = HudPill()
        column.addWidget(self.hud)
        body = QHBoxLayout()
        body.setSpacing(0)
        column.addLayout(body, 1)
        self.frame = GlowFrame()
        inside = QVBoxLayout(self.frame)
        inside.setContentsMargins(GUTTER, GUTTER, GUTTER, GUTTER)
        self.viewport = NativeViewport(self.host)
        inside.addWidget(self.viewport)
        body.addWidget(self.frame, 1)
        self.drawer = InspectorDrawer(mcp_url)
        body.addWidget(self.drawer)
        self.overlay = None
        self._layout_timer = QTimer(self, singleShot=True)
        self._layout_timer.timeout.connect(self._sync_geometry)
        self._focus_timer = QTimer(self, interval=35, singleShot=True)
        self._focus_timer.timeout.connect(self._try_human)
        self._monitor = QTimer(self, interval=1500)
        self._monitor.timeout.connect(self._check_overlay)
        if composite:
            try:
                self.overlay = ViewportOverlayWindow(self)
                self.overlay.takeoverRequested.connect(self._takeover)
                self._monitor.start()
            except Exception as exc:  # noqa: BLE001 - optional native effect must fail independently
                self.overlay = None
                shell.glass = False
                self.hud.notify(f"已关闭透明动画 · {exc}", 5000)
        self._shutdown_event = shutdown_event
        self._signals = QTimer(self, interval=100)
        if shutdown_event is not None:
            self._signals.timeout.connect(self._check_shutdown)
            self._signals.start()
        self.hud.pin.setChecked(always_on_top)
        self.hud.pin.setEnabled(self.host.available)
        self.hud.pin.toggled.connect(self._pin)
        self.hud.drawer.toggled.connect(self._inspect)
        self.drawer.widthChanged.connect(self._drawer_width)
        self.viewport.apps.select(config.app_preset)
        self.hud.start.clicked.connect(self._start)
        self.viewport.start.clicked.connect(self._start)
        self.hud.takeover.clicked.connect(lambda: self._takeover("ui_button"))
        self.hud.handback.clicked.connect(self._handback)
        self.hud.stop.clicked.connect(lambda: self._stop("ui_stop"))
        self._init_window_menu()
        self.host.emergency.connect(self._hotkey)
        self.viewport.geometryChanged.connect(self._schedule)
        self.viewport.parentInvalidated.connect(self._parent_lost)
        self.viewport.takeoverRequested.connect(self._takeover)
        self.controller.workspaceStarted.connect(self._bind)
        self.controller.snapshotChanged.connect(self._render)
        self.controller.eventsReceived.connect(self._events)
        self.controller.processesChanged.connect(self.drawer.set_processes)
        self.controller.operationFailed.connect(self._error)
        self.controller.cleanupFinished.connect(self.hud.clear_notice)
        self.controller.shutdownReady.connect(self._shutdown_ready)
        QApplication.instance().installEventFilter(self)
        QApplication.instance().aboutToQuit.connect(self._before_quit)
        area = self.screen().availableGeometry()
        width, height = ViewportTransform.from_dpr(
            config.screen_width, config.screen_height, self.devicePixelRatioF()
        ).window_size(glass=glass)
        self.setMinimumWidth(512 + 2 * shadow)
        self.resize(min(area.width(), width), min(area.height(), height))
        self.controller.publish(force=True)
        if not self.host.available:
            self.viewport.caption.setText("请在 Xorg 下启动，或使用 --ui tk")
            self.hud.notify(self.host.error, 6000)

    def _check_shutdown(self):
        if self._shutdown_event.is_set():
            self.close()

    def _check_overlay(self):
        if self.overlay and not self.host.supports_overlay():
            self._disable_overlay()

    def _disable_overlay(self):
        self._monitor.stop()
        if self.overlay.isActiveWindow():
            self.activateWindow()
        self.overlay.shutdown()
        self.overlay.deleteLater()
        self.overlay = None
        self.centralWidget().glass = False
        self.centralWidget().update()
        self.hud.notify("透明动画不可用，原生输入保护仍在运行")

    def _error(self, name, text):
        if self.closing and name != "stop":
            return
        if name == "start":
            self.viewport.show_error(text)
            return
        if name == "handback" and self.controller.arbiter.snapshot()["state"] == State.HUMAN_CONTROL:
            # publish() will retry focus with the latest generation and
            # the physical button-release barrier still in effect.
            self._focus_tries = 0
            self._focus_timer.stop()
            detail = f" · {text}" if text and text != "交还失败" else ""
            text = f"交还失败，仍由你控制{detail}"
        self.hud.notify(text, 5500)

    def _start(self):
        c = self.controller
        if self.closing or self._preparing or not c.can_start(c.arbiter.snapshot()):
            return
        self._preparing = True
        self.hud.clear_notice()
        try:
            xid = self.viewport.prepare_host(self.config.screen_width, self.config.screen_height)
            if self.closing:
                return
            c.start(preset=self.viewport.apps.selected, parent_xid=xid)
        except (RuntimeError, ValueError) as exc:
            self.viewport.release_host()
            self._error("start", str(exc))
        finally:
            self._preparing = False

    def _bind(self, handle):
        try:
            self.viewport.bind_workspace(handle)
            if warning := getattr(handle, "ime_warning", ""):
                self.hud.notify(warning, 6000)
            if self.overlay:
                rect = self.viewport.global_content_rect()
                if not rect.isEmpty():
                    self.overlay.sync_geometry(rect, self.viewport.transform(rect))
        except HostError as exc:
            self.hud.notify(str(exc), 5000)
            self._stop("embed_parent_lost")

    def _takeover(self, reason):
        if self.viewport.workspace_id and not self.closing:
            self.controller.takeover(reason)

    def _block(self):
        self._focus_timer.stop()
        self._focus_tries = 0
        if not self.viewport.blocked:
            self.viewport.set_input_blocked(True)
            self.viewport.focus_controller()

    def _handback(self):
        self.hud.clear_notice()
        self._block()
        if not self.viewport.invalid:
            self.controller.handback()

    def _stop(self, reason):
        if not self.closing:
            self.hud.clear_notice()
            self._block()
            self.controller.emergency_stop(reason)

    def _parent_lost(self):
        self.hud.notify("嵌入窗口已失效，正在停止工作区", 5000)
        self._stop("embed_parent_lost")

    def _try_human(self):
        c, view = self.controller, self.viewport
        if (
            self.closing
            or c.stopping
            or c.returning
            or view.invalid
            or not view.workspace_id
            or not self.isActiveWindow()
            or self.isMinimized()
            or not view.isVisible()
        ):
            return
        latest = c.arbiter.snapshot()
        if (
            latest["state"] != State.HUMAN_CONTROL
            or latest["workspace_id"] != view.workspace_id
            or latest["generation"] != self._snapshot["generation"]
        ):
            return
        # Hiding the tool can route ButtonRelease to InputShield, bypassing
        # Qt's cached mouse state. Query the physical server before unblocking.
        if self.host.buttons_down():
            if not view.invalid:
                self._focus_timer.start()
            return
        view.set_input_blocked(False)
        if view.focus_workspace():
            self._focus_tries = 0
            return
        view.set_input_blocked(True)
        self._focus_tries += 1
        if self._focus_tries < 12:
            self._focus_timer.start()
        else:
            self.hud.notify("工作区尚未获得焦点，请重新激活控制窗", 4500)

    def _render(self, snapshot):
        if self.closing:
            return
        c, view = self.controller, self.viewport
        state = State(snapshot["state"])
        self._snapshot = snapshot
        self._sync_grab()
        ready = c.can_start(snapshot) and self.host.available
        self.drawer.set_snapshot(snapshot)
        self.hud.set_state(
            state,
            starting=c.starting,
            stopping=c.stopping,
            taking=c.takeover_requested,
            returning=c.returning,
            can_start=ready,
            cleanup_error=c.cleanup_error if not c.stopping else "",
        )
        view.start.setEnabled(ready)
        view.apps.setEnabled(ready)
        self.frame.set_state(state)
        if self.overlay:
            self.overlay.set_context(snapshot["workspace_id"], snapshot["generation"])
            self.overlay.taking = c.takeover_requested
            if self.overlay.isActiveWindow() and state == State.HUMAN_CONTROL:
                # Some QPA plugins temporarily activate a non-focusable tool.
                self.activateWindow()
            self.overlay.set_control_state(state)
            if c.stopping:
                self.overlay.hide()
                self.overlay.clear_animations()
        if state == State.HUMAN_CONTROL and not (c.returning or c.stopping):
            if view.blocked and not self._focus_timer.isActive() and self._focus_tries < 12:
                self._try_human()
        else:
            self._block()
        if (
            state == State.STOPPED
            and view.parent_xid
            and not self._preparing
            and not c.starting
            and not c.stopping
            and not c.cleanup_error
            and c.wm.handle is None
            and not getattr(c.wm, "last_residual_pids", [])
        ):
            view.release_host()
        self._schedule()

    def _events(self, batch: UiEventBatchLike):
        if self.closing:
            return
        self.drawer.append_events(batch.events, batch.dropped)
        if self.overlay and batch.dropped:
            self.overlay.clear_animations()
        for event in batch.events:
            if (event.workspace_id, event.generation) != (
                self._snapshot["workspace_id"],
                self._snapshot["generation"],
            ):
                continue
            if event.phase in BLOCKED and (not self.overlay or not self.overlay.isVisible()):
                self.hud.notify(guard_message(event.code))
            if self.overlay:
                self.overlay.consume_event(event)

    def _inspect(self, expanded):
        if expanded and not self.drawer.width():
            self._collapsed_width = self.width()
        self.drawer.set_expanded(expanded)
        self.controller.set_inspecting(expanded)

    def _drawer_width(self, width):
        if self._collapsed_width and not (self.isMaximized() or self.isFullScreen()):
            available = self.screen().availableGeometry()
            # A window may already be wider than the current screen (for
            # example, after moving it to a higher-DPR monitor). Never shrink
            # the original frame to meet a smaller expansion budget.
            room = max(0, available.width() - self._collapsed_width)
            target = self._collapsed_width + min(width, room)
            self.resize(target, self.height())
            if self.frameGeometry().right() > available.right():
                self.move(
                    max(available.left(), available.right() - self.frameGeometry().width() + 1), self.y()
                )
        self._schedule()

    def _pin(self, enabled):
        if not self.host.set_above(enabled):
            self.hud.notify("窗口管理器未接受置顶请求")

    def _schedule(self):
        if not self.closing and not self._layout_timer.isActive():
            self._layout_timer.start(0)

    def _sync_grab(self):
        enabled = self.controller.starting or self._snapshot["state"] != State.STOPPED
        if self._top_xid is None or enabled == self._grab_requested:
            return
        self._grab_requested = enabled
        if not self.host.set_escape_grab_enabled(enabled):
            self.hud.notify("Ctrl+Shift+Esc 不可用，请使用急停按钮", 6000)

    def _sync_geometry(self):
        if self.closing or not self.isVisible() or self.isMinimized():
            return
        if self.host.available and self._top_xid != int(self.winId()):
            self._top_xid = int(self.winId())
            self.host.register_toplevel(self._top_xid)
            self._grab_requested = False
            self._sync_grab()
            if self.hud.pin.isChecked():
                self._pin(True)
        view = self.viewport
        if view.parent_xid and not view.invalid:
            view.sync_size()
        if not self.overlay:
            return
        rect = view.global_content_rect()
        if (
            not (self.isActiveWindow() or self.overlay.isActiveWindow())
            or rect.isEmpty()
            or not view.workspace_id
            or self._snapshot["state"] not in (*TAKEOVER_STATES, State.HANDOFF_PENDING)
            or self.controller.stopping
        ):
            self.overlay.hide()
            return
        self.overlay.sync_geometry(rect, view.transform(rect))
        if not self.overlay.isVisible():
            self.overlay.show()
            if (
                QGuiApplication.platformName() == "xcb"
                and self.overlay.windowHandle().format().alphaBufferSize() <= 0
            ):
                self._disable_overlay()

    def _hotkey(self):
        if self.controller.arbiter.snapshot()["state"] != State.STOPPED or self.controller.starting:
            self._stop("esc_hotkey")

    def _resize_edges(self, point):
        # The outer strip fits inside the viewport gutter and the HUD's
        # button margins, including when there is no compositor shadow.
        edges = Qt.Edge(0)
        if self.isMaximized() or self.isFullScreen() or not self.rect().contains(point):
            return edges
        if point.x() < RESIZE_MARGIN:
            edges |= Qt.Edge.LeftEdge
        elif point.x() >= self.width() - RESIZE_MARGIN:
            edges |= Qt.Edge.RightEdge
        if point.y() < RESIZE_MARGIN:
            edges |= Qt.Edge.TopEdge
        elif point.y() >= self.height() - RESIZE_MARGIN:
            edges |= Qt.Edge.BottomEdge
        return edges

    def _resize_cursor(self, point):
        cursor = RESIZE_CURSORS.get(self._resize_edges(point))
        if cursor is None:
            if self.testAttribute(Qt.WidgetAttribute.WA_SetCursor):
                self.unsetCursor()
        elif cursor != self.cursor().shape():
            self.setCursor(cursor)

    def _init_window_menu(self):
        self.window_menu = QMenu("窗口操作", self)
        self.window_menu.setAccessibleName("窗口操作菜单")
        self.window_menu.aboutToShow.connect(self._sync_window_menu_labels)
        self.window_actions = {}

        def register(key, label, slot, shortcut="", menu=None):
            action = QAction(label, self)
            if shortcut:
                action.setShortcut(QKeySequence(shortcut))
                action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
            action.triggered.connect(slot)
            self.addAction(action)
            if menu is not None:
                menu.addAction(action)
            self.window_actions[key] = action
            return action

        register("open_menu", "打开窗口菜单", self._open_window_menu, "Alt+Space")
        register("minimize", "最小化", self.showMinimized, "Ctrl+Alt+M", self.window_menu)
        register("maximize_restore", "最大化", self._toggle_maximize_restore, "Ctrl+Alt+X", self.window_menu)
        self.window_menu.addSeparator()

        move_menu = self.window_menu.addMenu("移动窗口")
        register("move_center", "居中", self._move_center, "Ctrl+Alt+C", move_menu)
        register("snap_left", "贴靠左侧", self._snap_left, "Ctrl+Alt+Home", move_menu)
        register("snap_right", "贴靠右侧", self._snap_right, "Ctrl+Alt+End", move_menu)
        move_menu.addSeparator()
        register("step_up", "向上微调", lambda: self._step_move(0, -MOVE_STEP), "Ctrl+Alt+Up", move_menu)
        register("step_down", "向下微调", lambda: self._step_move(0, MOVE_STEP), "Ctrl+Alt+Down", move_menu)
        register("step_left", "向左微调", lambda: self._step_move(-MOVE_STEP, 0), "Ctrl+Alt+Left", move_menu)
        register("step_right", "向右微调", lambda: self._step_move(MOVE_STEP, 0), "Ctrl+Alt+Right", move_menu)

        resize_menu = self.window_menu.addMenu("调整大小")
        register("wider", "加宽", lambda: self._step_resize(RESIZE_STEP, 0), "Ctrl+Shift+Right", resize_menu)
        register("narrower", "变窄", lambda: self._step_resize(-RESIZE_STEP, 0), "Ctrl+Shift+Left", resize_menu)
        register("taller", "增高", lambda: self._step_resize(0, RESIZE_STEP), "Ctrl+Shift+Down", resize_menu)
        register("shorter", "变矮", lambda: self._step_resize(0, -RESIZE_STEP), "Ctrl+Shift+Up", resize_menu)
        resize_menu.addSeparator()
        register("fit_workspace", "适应工作区", self._fit_workspace, "Ctrl+Alt+0", resize_menu)

        self.window_menu.addSeparator()
        register("close", "关闭", self.close, "Alt+F4", self.window_menu)
        self.hud.window_actions.setMenu(self.window_menu)

    def _sync_window_menu_labels(self):
        maximized = self.isMaximized() or self.isFullScreen()
        self.window_actions["maximize_restore"].setText("还原" if maximized else "最大化")

    def _open_window_menu(self):
        self._sync_window_menu_labels()
        anchor = self.hud.window_actions.mapToGlobal(QPoint(0, self.hud.window_actions.height()))
        self.window_menu.popup(anchor)
        self.window_menu.setFocus()

    def _toggle_maximize_restore(self):
        if self.isMaximized() or self.isFullScreen():
            self.showNormal()
        else:
            self.showMaximized()
        self._sync_window_menu_labels()

    def _effective_minimum_size(self) -> QSize:
        return self.minimumSize().expandedTo(self.minimumSizeHint())

    def _available_geometry(self) -> QRect:
        screen = self.screen() or QGuiApplication.primaryScreen()
        return screen.availableGeometry() if screen else self.geometry()

    def _clamp_geometry(self, rect: QRect) -> QRect:
        minimum = self._effective_minimum_size()
        area = self._available_geometry()
        width = max(minimum.width(), min(rect.width(), area.width()))
        height = max(minimum.height(), min(rect.height(), area.height()))
        max_x = max(area.left(), area.right() - width + 1)
        max_y = max(area.top(), area.bottom() - height + 1)
        x = min(max(rect.x(), area.left()), max_x)
        y = min(max(rect.y(), area.top()), max_y)
        return QRect(x, y, width, height)

    def _apply_window_geometry(self, rect: QRect) -> None:
        if self.isMaximized() or self.isFullScreen():
            self.showNormal()
        self.setGeometry(self._clamp_geometry(rect))
        self._schedule()

    def _move_center(self):
        area = self._available_geometry()
        rect = self._clamp_geometry(self.geometry())
        rect.moveCenter(area.center())
        self._apply_window_geometry(rect)

    def _snap_left(self):
        area = self._available_geometry()
        rect = self._clamp_geometry(self.geometry())
        rect.moveLeft(area.left())
        self._apply_window_geometry(rect)

    def _snap_right(self):
        area = self._available_geometry()
        rect = self._clamp_geometry(self.geometry())
        rect.moveRight(area.right())
        self._apply_window_geometry(rect)

    def _step_move(self, dx: int, dy: int):
        rect = QRect(self.geometry())
        rect.translate(dx, dy)
        self._apply_window_geometry(rect)

    def _step_resize(self, dw: int, dh: int):
        rect = QRect(self.geometry())
        rect.setSize(QSize(rect.width() + dw, rect.height() + dh))
        self._apply_window_geometry(rect)

    def _fit_workspace(self):
        glass = self.centralWidget().glass
        width, height = ViewportTransform.from_dpr(
            self.config.screen_width, self.config.screen_height, self.devicePixelRatioF()
        ).window_size(glass=glass)
        if self.drawer.isVisible() and self.drawer.width():
            width += self.drawer.width()
        self._apply_window_geometry(QRect(self.pos(), QSize(width, height)))

    def _drag_resize(self, point):
        edges, origin, initial = self._resize_drag
        delta = point - origin
        rect = QRect(initial)
        minimum = self._effective_minimum_size()
        # QRect's right and bottom coordinates are inclusive. Keep the
        # opposite edges anchored even after dragging past minimumSize.
        if edges & Qt.Edge.LeftEdge:
            rect.setLeft(min(rect.left() + delta.x(), rect.right() + 1 - minimum.width()))
        elif edges & Qt.Edge.RightEdge:
            rect.setWidth(max(minimum.width(), rect.width() + delta.x()))
        if edges & Qt.Edge.TopEdge:
            rect.setTop(min(rect.top() + delta.y(), rect.bottom() + 1 - minimum.height()))
        elif edges & Qt.Edge.BottomEdge:
            rect.setHeight(max(minimum.height(), rect.height() + delta.y()))
        self.setGeometry(rect)

    def _resize_event(self, obj, event):
        # Filter child presses before the HUD can interpret a top edge as
        # a title drag. Qt keeps delivering moves to the pressed widget.
        kind = event.type()
        if not isinstance(obj, QWidget) or obj.window() is not self:
            return False
        point = event.globalPosition().toPoint()
        if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            edges = self._resize_edges(self.mapFromGlobal(point))
            if not edges:
                return False
            resize = getattr(self.windowHandle(), "startSystemResize", None)
            try:
                started = resize and resize(edges)
            except RuntimeError:
                started = False
            if not started:
                self._resize_drag = edges, point, self.geometry()
        elif kind == QEvent.Type.MouseMove and event.buttons() & Qt.MouseButton.LeftButton:
            self._drag_resize(point)
        elif kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            self._resize_drag = None
            self._resize_cursor(self.mapFromGlobal(point))
        else:
            return False
        event.accept()
        return True

    def eventFilter(self, obj, event):
        kind = event.type()
        if self.closing:
            return False
        if (
            kind == QEvent.Type.MouseButtonPress
            or self._resize_drag
            and kind in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonRelease)
        ) and self._resize_event(obj, event):
            return True
        if obj is self.overlay and kind == QEvent.Type.WindowDeactivate:
            self._schedule()
        if obj is self:
            if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove) and not self._resize_drag:
                self._resize_cursor(event.position().toPoint())
            if kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowStateChange, QEvent.Type.Hide):
                self.unsetCursor()
            if kind in (QEvent.Type.WindowStateChange, QEvent.Type.Hide, QEvent.Type.WindowDeactivate):
                self._resize_drag = None
            if self.overlay and kind in (QEvent.Type.Hide, QEvent.Type.WindowStateChange):
                self.overlay.hide()
            if kind == QEvent.Type.WinIdChange:
                self._top_xid = None
                self.viewport.invalidate()
            if kind in (
                QEvent.Type.Move,
                QEvent.Type.Resize,
                QEvent.Type.Show,
                QEvent.Type.Hide,
                QEvent.Type.WindowStateChange,
                QEvent.Type.WindowActivate,
                QEvent.Type.WindowDeactivate,
                QEvent.Type.WinIdChange,
                QEvent.Type.DevicePixelRatioChange,
                QEvent.Type.ScreenChangeInternal,
            ):
                self._schedule()
            if kind == QEvent.Type.WindowActivate and self._snapshot["state"] == State.HUMAN_CONTROL:
                self._focus_tries = 0
                self._focus_timer.start()
        if (
            kind not in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress)
            or event.key() != Qt.Key.Key_Escape
            or not isinstance(obj, QWidget)
            or obj.window() not in (self, self.overlay)
        ):
            return False
        state = self.controller.arbiter.snapshot()["state"]
        if state == State.STOPPED and not self.controller.starting:
            return False
        modifiers = event.modifiers()
        combo = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
        if modifiers != combo and (
            modifiers != Qt.KeyboardModifier.NoModifier or state == State.HUMAN_CONTROL
        ):
            return False
        event.accept()
        if kind == QEvent.Type.KeyPress and not event.isAutoRepeat():
            self._stop("esc_hotkey")
        return True

    def closeEvent(self, event):
        if self.released:
            event.accept()
            return
        event.ignore()
        if self.closing:
            return
        self.closing = True
        # Revoke any in-flight launch eligibility synchronously BEFORE any X11 I/O.
        self.controller.cancel_pending_launch()
        self._signals.stop()
        self._layout_timer.stop()
        self._monitor.stop()
        self.drawer.animation.stop()
        self._block()
        self.host.set_escape_grab_enabled(False)
        if self.overlay:
            self.overlay.shutdown()
        self.centralWidget().setEnabled(False)
        for widget in (self.frame, self.hud.orb, self.viewport.orb, self.viewport.loading_orb):
            widget.timer.stop()
        self.controller.shutdown()

    def _before_quit(self):
        self._quitting = True
        if not self.closing:
            self.close()
        self.controller.finish_before_quit()
        if not self.released:
            self._release()

    def _shutdown_ready(self):
        error = self.controller.cleanup_error
        if error:
            message = f"{error}。仍无法确认所有进程已退出，请检查残留进程。"
            print(f"[collab-os] {message}", file=sys.stderr, flush=True)
            if not self._quitting:
                # Keep the shield and the native parent alive until acknowledged.
                self._cleanup_warning = QMessageBox(
                    QMessageBox.Icon.Warning, "工作区清理失败", message, QMessageBox.StandardButton.Ok, self
                )
                self._cleanup_warning.setTextFormat(Qt.TextFormat.PlainText)
                self._cleanup_warning.button(QMessageBox.StandardButton.Ok).setText("知道了")
                self._cleanup_warning.finished.connect(self._release)
                self._cleanup_warning.open()
                return
        self._release()

    def _release(self):
        if self.released:
            return
        self.closing = True
        app = QApplication.instance()
        app.removeEventFilter(self)
        app.aboutToQuit.disconnect(self._before_quit)
        if self.overlay:
            self.overlay.shutdown()
        self.host.unregister_window()
        self.viewport.release_host()
        self.host.close()
        self.released = True
        self.close()


def run_codex_ui(
    *,
    config: WorkspaceConfig,
    workspace_manager: WorkspaceManager,
    arbiter: ControlArbiter,
    mcp_url: str,
    always_on_top: bool = False,
    overlay_enabled: bool = True,
    shutdown_event: threading.Event | None = None,
) -> int:
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("Codex 控制窗必须在主线程启动")
    app = QApplication.instance() or QApplication([])
    window = CodexWindow(
        config=config,
        workspace_manager=workspace_manager,
        arbiter=arbiter,
        mcp_url=mcp_url,
        always_on_top=always_on_top,
        overlay_enabled=overlay_enabled,
        shutdown_event=shutdown_event,
    )
    window.show()
    return app.exec()
