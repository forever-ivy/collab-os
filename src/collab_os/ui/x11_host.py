"""GUI-thread X11 connection dedicated to our own window hierarchy."""

from __future__ import annotations

from contextlib import suppress

from PySide6.QtCore import QObject, QSocketNotifier, QTimer, Signal
from PySide6.QtGui import QGuiApplication


class HostError(RuntimeError):
    pass


class X11Host(QObject):
    clicked = Signal()
    invalidated = Signal()
    emergency = Signal()

    def __init__(self, parent=None, *, connection=None):
        super().__init__(parent)
        self._display = None
        self._top = self._embed = self._shield = None
        self._key = None
        self._notifier = None
        self._lost = False
        self._queued = QTimer(self, singleShot=True)
        self._queued.timeout.connect(self._drain)
        self.error = "嵌入工作区需要 X11，请在 Xorg 下启动，或使用 --ui tk"
        if connection is None and QGuiApplication.platformName() != "xcb":
            return
        try:
            from Xlib import XK, X, display, error
            from Xlib.protocol import event

        except ImportError as exc:
            self.error = f"无法加载 python-xlib · {exc}"
            return
        self.X, self.XK, self.errors, self.events = X, XK, error, event
        try:
            self._display = connection or display.Display()
            self._screen = self._display.screen()
            self._notifier = QSocketNotifier(self._display.fileno(), QSocketNotifier.Type.Read, self)
            self._notifier.activated.connect(self._drain)
        except (error.DisplayError, error.ConnectionClosedError, error.XauthError, OSError) as exc:
            self.error = f"无法连接宿主 X11 · {exc}"
            self.close()

    @property
    def available(self):
        return self._display is not None

    def _sync(self, trap):
        self._display.sync()
        # A reply can drain the fd into python-xlib's own event queue.
        if self._display.pending_events():
            self._queued.start(0)
        if trap.get_error() is not None:
            raise HostError(type(trap.get_error()).__name__)

    def supports_overlay(self):
        if not self.available:
            return False
        try:
            name = f"_NET_WM_CM_S{self._display.get_default_screen()}"
            owner = self._display.get_selection_owner(self._display.intern_atom(name))
            return bool(owner) and any(
                depth.depth == 32 and any(v.visual_class == self.X.TrueColor for v in depth.visuals)
                for depth in self._screen.allowed_depths
            )
        except (self.errors.XError, self.errors.ConnectionClosedError, OSError):
            return False
        finally:
            self._queued.start(0)

    def register_toplevel(self, xid: int) -> bool:
        self.unregister_window()
        if not self.available or not xid or xid == self._screen.root.id:
            return False
        self._top = self._display.create_resource_object("window", xid)
        return True

    def set_escape_grab_enabled(self, enabled: bool) -> bool:
        """All lock combinations on our toplevel, or none. Never grab on root."""
        if not enabled:
            if self._key and self._top:
                with suppress(self.errors.ConnectionClosedError, self.errors.XError, OSError):
                    self._top.ungrab_key(self._key, self.X.AnyModifier, onerror=self.errors.CatchError())
                    self._display.flush()
            self._key = None
            return True
        if not self._top:
            return False
        if self._key:
            return True
        d, X = self._display, self.X
        try:
            self._key = d.keysym_to_keycode(self.XK.string_to_keysym("Escape"))
            if not self._key:
                return False
            num = d.keysym_to_keycode(self.XK.string_to_keysym("Num_Lock"))
            masks = {X.ShiftMask | X.ControlMask}
            for modifier in [X.LockMask] + [
                1 << i for i, keys in enumerate(d.get_modifier_mapping()) if num and num in keys
            ]:
                masks |= {mask | modifier for mask in masks}
            trap = self.errors.CatchError()
            for mask in masks:
                self._top.grab_key(self._key, mask, False, X.GrabModeAsync, X.GrabModeAsync, onerror=trap)
            self._sync(trap)
            return True
        except (HostError, self.errors.XError, self.errors.ConnectionClosedError, OSError):
            self.set_escape_grab_enabled(False)
            return False

    def unregister_window(self):
        self.set_escape_grab_enabled(False)
        self._top = None

    def set_above(self, enabled: bool) -> bool:
        if not self._top:
            return False
        try:
            atom = self._display.intern_atom
            message = self.events.ClientMessage(
                window=self._top,
                client_type=atom("_NET_WM_STATE"),
                data=(32, [int(enabled), atom("_NET_WM_STATE_ABOVE"), 0, 1, 0]),
            )
            trap = self.errors.CatchError()
            self._screen.root.send_event(
                message,
                event_mask=self.X.SubstructureRedirectMask | self.X.SubstructureNotifyMask,
                onerror=trap,
            )
            self._sync(trap)
            return True
        except (HostError, self.errors.XError, self.errors.ConnectionClosedError, OSError):
            return False

    def prepare(self, xid: int, width: int, height: int) -> int:
        if not self.available:
            raise HostError(self.error)
        if self._embed or not xid or xid == self._screen.root.id:
            raise HostError("无效的嵌入容器")
        self._lost = False
        X, screen = self.X, self._screen
        parent = self._display.create_resource_object("window", xid)
        trap = self.errors.CatchError()
        try:
            self._embed = parent.create_window(
                0,
                0,
                width,
                height,
                0,
                screen.root_depth,
                X.InputOutput,
                screen.root_visual,
                colormap=screen.default_colormap,
                border_pixel=0,
                background_pixel=screen.black_pixel,
                event_mask=X.StructureNotifyMask,
                onerror=trap,
            )
            self._shield = parent.create_window(
                0,
                0,
                width,
                height,
                0,
                0,
                X.InputOnly,
                X.CopyFromParent,
                event_mask=(
                    X.ButtonPressMask
                    | X.ButtonReleaseMask
                    | X.PointerMotionMask
                    | X.EnterWindowMask
                    | X.LeaveWindowMask
                    | X.StructureNotifyMask
                ),
                onerror=trap,
            )
            self._shield.map(onerror=trap)
            self._embed.map(onerror=trap)
            self._shield.raise_window(onerror=trap)
            self._sync(trap)
            return self._embed.id
        except Exception as exc:
            self.release()
            raise HostError(f"原生输入门禁创建失败 · {exc}") from exc

    def _invalidate(self):
        if not self._lost:
            self._lost = True
            self.invalidated.emit()

    def _drain(self):
        if not self.available:
            return
        X = self.X
        try:
            while self._display.pending_events():
                event = self._display.next_event()
                target = getattr(event, "window", None)
                if event.type == X.KeyPress and target == self._top and event.detail == self._key:
                    self.emergency.emit()
                elif self._embed and not self._lost:
                    if event.type == X.DestroyNotify and target in (self._embed, self._shield):
                        self._invalidate()
                    elif event.type == X.ButtonPress and target == self._shield and event.detail == 1:
                        self.clicked.emit()
        except (self.errors.ConnectionClosedError, OSError):
            self._notifier.setEnabled(False)
            self._invalidate()

    def block(self, blocked: bool):
        if not self._shield or self._lost:
            return
        try:
            trap = self.errors.CatchError()
            if blocked:
                self._shield.map(onerror=trap)
                self._shield.raise_window(onerror=trap)
            else:
                self._shield.unmap(onerror=trap)
            self._sync(trap)
        except (HostError, self.errors.XError, self.errors.ConnectionClosedError, OSError):
            self._invalidate()

    def buttons_down(self) -> bool:
        if not self._embed or self._lost:
            return True
        X = self.X
        try:
            mask = self._embed.query_pointer().mask
            return bool(
                mask & (X.Button1Mask | X.Button2Mask | X.Button3Mask | X.Button4Mask | X.Button5Mask)
            )
        except (self.errors.XError, self.errors.ConnectionClosedError, OSError):
            self._invalidate()
            return True
        finally:
            self._queued.start(0)

    def _focus(self, target):
        trap = self.errors.CatchError()
        target.set_input_focus(self.X.RevertToParent, self.X.CurrentTime, onerror=trap)
        self._sync(trap)
        self._queued.start(0)
        return self._display.get_input_focus().focus == target

    def focus_controller(self):
        if self._top and not self._lost:
            try:
                return self._focus(self._top)
            except (HostError, self.errors.XError, self.errors.ConnectionClosedError, OSError):
                self._invalidate()
        return False

    def focus_workspace(self, width: int, height: int) -> bool:
        if not self._embed or self._lost:
            return False
        try:
            children = self._embed.query_tree().children
            for child in reversed(children):
                attrs = child.get_attributes()
                if attrs.map_state != self.X.IsViewable or attrs.win_class != self.X.InputOutput:
                    continue
                geometry = child.get_geometry()
                if (geometry.width, geometry.height) == (
                    width,
                    height,
                ) and child.query_tree().parent == self._embed:
                    return self._focus(child)
        except (HostError, self.errors.BadWindow, self.errors.BadMatch, self.errors.BadDrawable):
            # Child not mapped yet, or Xephyr exited between QueryTree and SetInputFocus.
            return False
        except (self.errors.ConnectionClosedError, OSError):
            self._invalidate()
        return False

    def release(self):
        if not self._embed:
            return
        windows = self._shield, self._embed
        self._shield = self._embed = None
        with suppress(self.errors.ConnectionClosedError, self.errors.XError, OSError):
            for window in windows:
                if window:
                    window.destroy(onerror=self.errors.CatchError())
            self._display.sync()
            # Xlib may immediately recycle a destroyed XID. Retire pending
            # DestroyNotify events while neither old window is bound.
            self._drain()

    def close(self):
        if self._notifier:
            self._notifier.setEnabled(False)
        self.unregister_window()
        self.release()
        self._queued.stop()
        if self.available:
            with suppress(OSError, self.errors.ConnectionClosedError):
                self._display.close()
            self._display = None
