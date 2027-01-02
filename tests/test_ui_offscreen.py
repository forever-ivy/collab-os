"""Exercise the real Qt event loop without a display, subprocesses or a backend patch."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest

os.environ["QT_QPA_PLATFORM"] = "offscreen"
pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QRect, Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from collab_os import FakeExecutor, ProcessRecord, WorkspaceConfig
from collab_os.models import ControlState as State
from collab_os.ui import codex_window, controller
from collab_os.ui.theme import DRAWER_WIDTH
from collab_os.ui.x11_host import HostError


@dataclass(frozen=True, slots=True)
class FakeUiEvent:
    seq: int
    monotonic_ts: float
    workspace_id: str
    generation: int
    state: str
    event: str
    code: str
    action: str = ""
    phase: str = ""
    op_id: str = ""
    view_id: str = ""
    x: int | None = None
    y: int | None = None
    width: int | None = None
    height: int | None = None
    text_preview: str = ""
    text_length: int | None = None
    key: str = ""
    request_generation: int | None = None
    action_generation: int | None = None
    reason: str = ""
    message: str = ""


@dataclass(frozen=True, slots=True)
class FakeUiEventBatch:
    events: tuple[FakeUiEvent, ...]
    dropped: int = 0


class FakeHandle(SimpleNamespace):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.exited = threading.Event()


class FakeWorkspaceManager:
    def __init__(self, log):
        self.log = log
        self.handle = None
        self.gate = threading.Event()
        self.gate.set()
        self.scans = 0
        self.last_residual_pids = []
        self.exit_early = False
        self.cleanup_failures = 0
        self.cleanup_calls = 0
        self.cleanup_timeouts = []
        self.ime_warning = ""
        self.ime_resets = []

    def start_workspace(self, app_preset=None, app_url=None, *, parent_xid=None):
        assert threading.current_thread() is not threading.main_thread()
        self.log.append(("launch", app_preset, app_url, parent_xid))
        assert self.gate.wait(4)
        self.handle = FakeHandle(
            workspace_id="ws-test",
            display_num=99,
            display_str=":99",
            xauth_path="/unused",
            runtime_dir="/unused",
            app_preset=app_preset,
            screen_width=1024,
            screen_height=680,
            parent_xid=parent_xid,
            ime_warning=self.ime_warning,
        )
        if self.exit_early:
            self.handle.exited.set()
        return self.handle

    def reset_input_method_for_agent(self, timeout_sec):
        assert threading.current_thread() is not threading.main_thread()
        self.ime_resets.append(timeout_sec)
        return True, ""

    def stop_all(self, reason="stop", *, timeout_sec=None):
        assert threading.current_thread() is not threading.main_thread()
        self.cleanup_calls += 1
        self.cleanup_timeouts.append(timeout_sec)
        if self.cleanup_failures:
            self.cleanup_failures -= 1
            self.last_residual_pids = [1234]
            raise RuntimeError("无法回收进程组")
        self.last_residual_pids = []
        self.log.append("reaped")
        self.handle = None
        return {"reason": reason, "residual_pids": []}

    def process_tree(self):
        assert threading.current_thread() is not threading.main_thread()
        self.scans += 1
        return [ProcessRecord("xephyr", 11, 12, 13, "not displayed")]


class FakeArbiter:
    def __init__(self, wm, log):
        self.wm, self.log = wm, log
        self.data = {
            "state": "STOPPED",
            "workspace_id": "",
            "display": "",
            "generation": 0,
            "latest_view_id": None,
            "view_consumed": False,
            "must_observe": True,
            "inflight_op_id": None,
            "stop_reason": "not_started",
            "last_reject_reason": "",
            "screen_size": None,
            "cleanup_ok": True,
            "cleanup_error": "",
        }
        self.events = []
        self.dropped = 0
        self.unsubscribed = False
        self.gate = threading.Event()
        self.gate.set()
        self.attach_gate = threading.Event()
        self.attach_gate.set()
        self.executors = []
        self.takes = []
        self.stops = []
        self.reject_handback = False
        self.token = 0
        self.bindings = []
        self.cancelled = []
        self.commits = []
        self.retry_timeouts = []
        self.reset_ime = None
        self.legacy_snapshot = False

    def set_handback_reset_ime_callback(self, callback):
        self.reset_ime = callback

    def subscribe_events(self, *, replay=0):
        assert replay >= 0
        return 41

    def drain_events(self, subscription_id, *, limit=128):
        assert not self.unsubscribed and subscription_id == 41
        batch = FakeUiEventBatch(tuple(self.events[:limit]), self.dropped)
        del self.events[:limit]
        self.dropped = 0
        return batch

    def unsubscribe_events(self, subscription_id):
        assert subscription_id == 41 and not self.unsubscribed
        self.unsubscribed = True
        self.log.append("unsubscribe")

    def snapshot(self):
        data = self.data.copy()
        if self.legacy_snapshot:
            del data["cleanup_ok"], data["cleanup_error"]
        return data

    def begin_launch_token(self):
        self.token += 1
        self.log.append(("token", self.token))
        return self.token

    def bind_launch_workspace(self, token, workspace_id):
        assert threading.current_thread() is not threading.main_thread()
        self.bindings.append((token, workspace_id))
        return self.token == token

    def cancel_launch_token(self, token):
        assert threading.current_thread() is threading.main_thread()
        self.cancelled.append(token)
        if token is None or self.token == token:
            self.token += 1

    def attach_workspace(self, workspace_id, executor, *, display_str="", launch_token=None):
        self.executors.append(executor)
        assert self.attach_gate.wait(4)
        if launch_token != self.token:
            return SimpleNamespace(ok=False, code="STOPPED", message="启动已取消")
        if launch_token:
            assert (launch_token, workspace_id) in self.bindings
        self.commits.append(launch_token)
        self.data.update(
            state="IDLE",
            workspace_id=workspace_id,
            display=display_str,
            generation=self.data["generation"] + 1,
            stop_reason="",
        )
        return SimpleNamespace(ok=True)

    def request_takeover(self, reason="ui_button"):
        assert threading.current_thread() is not threading.main_thread()
        self.takes.append(reason)
        self.data["state"] = "HANDOFF_PENDING"
        assert self.gate.wait(4)
        if self.data["state"] == "HANDOFF_PENDING":
            self.data.update(state="HUMAN_CONTROL", generation=self.data["generation"] + 1)
        return SimpleNamespace(ok=True)

    def handback(self):
        assert threading.current_thread() is not threading.main_thread()
        self.log.append("handback")
        if self.reject_handback:
            return SimpleNamespace(ok=False, message="交还失败")
        if self.reset_ime:
            assert self.reset_ime(1.5) == (True, "")
        self.data.update(state="AGENT_RUNNING", generation=self.data["generation"] + 1, must_observe=True)
        return SimpleNamespace(ok=True)

    def emergency_stop(self, reason="ui_stop"):
        assert threading.current_thread() is not threading.main_thread()
        self.token += 1
        self.stops.append(reason)
        if self.data["state"] != "STOPPED":
            self.data.update(state="STOPPED", generation=self.data["generation"] + 1, stop_reason=reason)
            if self.executors:
                self.executors[-1].close()
            return self._cleanup(reason)
        return SimpleNamespace(ok=True, data=self.snapshot())

    def retry_cleanup(self, *, timeout_sec):
        assert threading.current_thread() is not threading.main_thread()
        assert self.data["state"] == "STOPPED" and timeout_sec > 0
        self.retry_timeouts.append(timeout_sec)
        return self._cleanup("retry_cleanup", timeout_sec)

    def _cleanup(self, reason, timeout_sec=None):
        try:
            result = self.wm.stop_all(reason, timeout_sec=timeout_sec)
        except RuntimeError as exc:
            self.data.update(cleanup_ok=False, cleanup_error=str(exc))
        else:
            self.data.update(
                cleanup_ok=result.get("cleanup_ok", True), cleanup_error=result.get("cleanup_error", "")
            )
        return SimpleNamespace(ok=True, data=self.data.copy())


class FakeX11Host(QObject):
    clicked = Signal()
    invalidated = Signal()
    emergency = Signal()
    available = True
    held = False
    composite = True
    fail = False

    def __init__(self, parent):
        super().__init__(parent)
        self.log = []

    def supports_overlay(self):
        return self.composite

    def register_toplevel(self, xid):
        self.log.append(("toplevel", xid))
        return True

    def set_escape_grab_enabled(self, enabled):
        self.log.append(("grab", enabled))
        return True

    def unregister_window(self):
        self.log.append("ungrab")

    def set_above(self, enabled):
        self.log.append(("above", enabled))
        return True

    def prepare(self, xid, width, height):
        assert xid > 0
        if self.fail:
            raise HostError("门禁创建失败")
        self.log.append(("parent", width, height))
        return 12345678

    def block(self, blocked):
        self.log.append(("block", blocked))

    def buttons_down(self):
        return self.held

    def focus_workspace(self, width, height):
        self.log.append(("focus", width, height))
        return True

    def focus_controller(self):
        self.log.append("controller")
        return True

    def release(self):
        self.log.append("release")

    def close(self):
        self.log.append("close")


def wait_for(condition, timeout=2000):
    deadline = time.monotonic() + timeout / 1000
    while not condition() and time.monotonic() < deadline:
        QTest.qWait(10)
    assert condition()


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def make_window(app, monkeypatch):
    windows = []
    monkeypatch.setattr(codex_window, "X11Host", FakeX11Host)
    monkeypatch.setattr(controller, "GuardedX11Executor", lambda display, auth: FakeExecutor())

    def make(**kwargs):
        log = []
        wm = FakeWorkspaceManager(log)
        arbiter = FakeArbiter(wm, log)
        win = codex_window.CodexWindow(
            config=WorkspaceConfig(),
            workspace_manager=wm,
            arbiter=arbiter,
            mcp_url="http://127.0.0.1/" + "path" * 60,
            **kwargs,
        )
        windows.append(win)
        win.host.log = log
        win.show()
        win.activateWindow()
        QTest.qWait(35)
        return win, arbiter, wm, log

    yield make
    for win in windows:
        if isValid(win):
            win.controller.arbiter.gate.set()
            win.controller.arbiter.attach_gate.set()
            win.controller.wm.gate.set()
            if not win.released:
                win.close()
                wait_for(lambda win=win: win.released)
            win.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def launch(win):
    win.viewport.start.click()
    wait_for(lambda: win.viewport.workspace_id is not None)
    if win.overlay:
        wait_for(lambda: win.overlay.isVisible())


@pytest.mark.parametrize(
    "state,label,colour,actions",
    [
        ("STOPPED", "工作区已停止", "#71717A", {"start"}),
        ("IDLE", "工作区就绪", "#38BDF8", {"takeover", "stop"}),
        ("AGENT_RUNNING", "智能体正在操作", "#339CFF", {"takeover", "stop"}),
        ("HANDOFF_PENDING", "正在交接…", "#F59E0B", {"stop"}),
        ("HUMAN_CONTROL", "你已接管控制权", "#22C55E", {"handback", "stop"}),
    ],
)
def test_five_states(make_window, state, label, colour, actions):
    from collab_os.ui.theme import STATES

    win, arb, _, _ = make_window()
    arb.data["state"] = state
    win.controller.publish()
    assert win.hud.status.text() == label
    assert win.frame.state == win.hud.orb.state == State(state)
    assert STATES[win.frame.state].colour == colour
    assert {
        key for key in ("start", "takeover", "handback", "stop") if getattr(win.hud, key).isVisible()
    } == actions
    assert win.hud.pin.isVisible() and win.hud.drawer.isVisible()


def test_one_click_and_release_barrier(make_window):
    win, arb, wm, log = make_window()
    assert win.viewport.start.isVisible()
    win.viewport.apps.options["firefox"].click()
    assert win.viewport.apps.selected == "firefox"
    launch(win)
    assert ("launch", "firefox", win.config.app_url, 12345678) in log
    arb.gate.clear()
    win.host.held = True
    QTest.mouseClick(win.overlay, Qt.MouseButton.RightButton)
    assert not arb.takes
    QTest.mouseClick(win.overlay, Qt.MouseButton.LeftButton)
    win.host.clicked.emit()
    wait_for(lambda: win.frame.state == State.HANDOFF_PENDING)
    QTest.mouseClick(win.overlay, Qt.MouseButton.LeftButton)
    assert arb.takes == ["viewport_click"] and win.viewport.blocked
    assert ("block", False) not in log
    arb.gate.set()
    wait_for(lambda: win.frame.state == State.HUMAN_CONTROL)
    assert win.viewport.blocked and not win.overlay.isVisible()
    win.host.held = False
    wait_for(lambda: not win.viewport.blocked)
    assert log[-2:] == [("block", False), ("focus", 1024, 680)]
    win.hud.handback.click()
    wait_for(lambda: win.frame.state == State.AGENT_RUNNING)
    assert log[-3:] == [("block", True), "controller", "handback"]
    assert win.viewport.blocked and arb.data["must_observe"]
    assert wm.scans == 0


def test_no_overlay_and_failed_handback(make_window):
    win, arb, _, log = make_window(overlay_enabled=False)
    assert win.overlay is None
    launch(win)
    win.host.clicked.emit()
    wait_for(lambda: not win.viewport.blocked)
    arb.reject_handback = True
    win.hud.handback.click()
    wait_for(lambda: not win.controller.returning)
    assert not win.viewport.blocked
    assert "交还失败，仍由你控制" in win.hud.notice.text()
    arb.events.append(
        FakeUiEvent(
            1,
            time.monotonic(),
            "ws-test",
            2,
            "HUMAN_CONTROL",
            "press_rejected",
            "HUMAN_IN_CONTROL",
            phase="rejected",
        )
    )
    wait_for(lambda: "已拦截" in win.hud.notice.text())
    win.host.emergency.emit()
    wait_for(lambda: "reaped" in log)
    assert arb.stops == ["esc_hotkey"]


@pytest.mark.parametrize("state", list(State))
@pytest.mark.parametrize("combo", [False, True])
def test_escape_matrix(make_window, state, combo):
    win, arb, _, _ = make_window()
    arb.data["state"] = state.value
    win.controller.publish()
    modifiers = (
        Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.ControlModifier
        if combo
        else Qt.KeyboardModifier.NoModifier
    )
    expected = state != State.STOPPED and (combo or state != State.HUMAN_CONTROL)
    for kind in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress):
        key = QKeyEvent(kind, Qt.Key.Key_Escape, modifiers)
        assert win.eventFilter(win.hud.stop, key) is expected
    if expected:
        wait_for(lambda: arb.stops == ["esc_hotkey"])
    else:
        assert not arb.stops


def test_stop_is_independent_of_waiting_takeover(make_window):
    win, arb, _, log = make_window()
    launch(win)
    arb.gate.clear()
    win.hud.takeover.click()
    wait_for(lambda: win.frame.state == State.HANDOFF_PENDING)
    QTest.keyClick(win, Qt.Key.Key_Escape)
    wait_for(lambda: "reaped" in log)
    assert arb.stops == ["esc_hotkey"] and win.controller.takeover_requested
    assert not win.viewport.start.isEnabled()
    arb.gate.set()
    wait_for(lambda: win.viewport.start.isEnabled())


@pytest.mark.parametrize("stall", ["launch", "attach"])
def test_close_during_launch(make_window, stall):
    win, arb, wm, log = make_window()
    gate = wm.gate if stall == "launch" else arb.attach_gate
    gate.clear()
    win.viewport.start.click()
    win.hud.start.click()
    wait_for(lambda: any(isinstance(e, tuple) and e[0] == "launch" for e in log))
    if stall == "attach":
        wait_for(lambda: bool(arb.executors))
    win.close()
    wait_for(lambda: "window_closed" in arb.stops)
    assert win.isVisible() and "release" not in log
    gate.set()
    wait_for(lambda: win.released)
    assert sum(isinstance(e, tuple) and e[0] == "launch" for e in log) == 1
    assert wm.handle is None and all(ex.closed for ex in arb.executors)
    assert not arb.commits
    assert log.index("reaped") < log.index("unsubscribe") < log.index("release")
    assert not win.controller.poll.isActive()


def test_shutdown_event_and_delete(make_window):
    signal = threading.Event()
    win, arb, _, log = make_window(shutdown_event=signal)
    launch(win)
    win.hud.drawer.click()
    signal.set()
    wait_for(lambda: win.released)
    assert arb.unsubscribed and arb.stops == ["window_closed"]
    assert not win.isVisible() and not win.overlay.isVisible()
    win.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not isValid(win)
    before = log.copy()
    QTest.qWait(110)
    assert log == before


def test_parent_loss_and_restart(make_window):
    win, arb, _, log = make_window()
    launch(win)
    win.host.invalidated.emit()
    wait_for(lambda: win.viewport.start.isEnabled())
    assert arb.stops == ["embed_parent_lost"] and win.viewport.blocked
    assert log.index("reaped") < log.index("release")
    launch(win)
    assert win.viewport.workspace_id == "ws-test"


def test_shield_failure_prevents_launch(make_window):
    win, _arb, wm, _ = make_window()
    win.host.fail = True
    win.viewport.start.click()
    assert not win.controller.starting and wm.handle is None
    assert "门禁创建失败" in win.viewport.error.text() and win.viewport.start.isVisible()


@pytest.mark.parametrize("desktop_width", [400, 800, 1440])
def test_drawer_does_not_resize_native_surface(make_window, desktop_width, monkeypatch):
    win, arb, wm, log = make_window()
    win.resize(680, 550)
    launch(win)
    size = win.viewport.surface.size()
    original_view = win.viewport.size()
    desktop = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, desktop_width, 900))
    monkeypatch.setattr(win, "screen", lambda: desktop)
    assert win.drawer.isHidden()
    arb.data["latest_view_id"] = "long" * 200
    win.controller.publish()
    win.hud.drawer.click()
    wait_for(lambda: win.drawer.width() == DRAWER_WIDTH)
    wait_for(lambda: "PGID 13" in win.drawer.processes.toPlainText())
    assert win.width() == max(680, min(desktop_width, 680 + DRAWER_WIDTH))
    if desktop_width >= 680 + DRAWER_WIDTH:
        assert win.viewport.size() == original_view
    field = win.drawer.values["latest_view_id"]
    assert field.toPlainText() == arb.data["latest_view_id"]
    assert field.document().size().height() > 100 and field.verticalScrollBar().maximum() == 0
    assert win.drawer.values["MCP URL"].toPlainText().endswith("path" * 60)
    assert win.viewport.surface.size() == size
    # Exercise scroll offsets even on high-DPR desktops that fit the full
    # workspace and drawer together.
    win.resize(680, 550)
    QTest.qWait(30)
    assert win.viewport.global_content_rect().width() < size.width()
    win.viewport.scroll.horizontalScrollBar().setValue(55)
    QTest.qWait(40)
    assert win.overlay.transform.content_x == -55
    win.hud.drawer.click()
    wait_for(lambda: win.drawer.isHidden())
    assert win.width() == 680
    assert win.viewport.surface.size() == size
    assert log.count(("parent", 1024, 680)) == 1
    assert wm.scans and not win.controller.scan.isActive()


def click_event():
    return FakeUiEvent(
        1,
        time.monotonic(),
        "ws-test",
        1,
        "IDLE",
        "click_authorized",
        "OK",
        action="click",
        phase="authorized",
        op_id="ok",
        x=30,
        y=40,
        width=1024,
        height=680,
        action_generation=1,
    )


def test_click_pairing_failure_and_staleness(make_window):
    win, arb, _, _ = make_window()
    launch(win)
    overlay = win.overlay
    event = click_event()
    done = replace(event, seq=2, phase="done", event="click_done")
    overlay.consume_event(event)
    overlay.consume_event(replace(done, op_id="different"))
    overlay.consume_event(replace(done, x=22))
    overlay.consume_event(replace(done, action_generation=0))
    assert overlay.ripples == []
    overlay.consume_event(done)
    overlay.consume_event(done)
    assert len(overlay.ripples) == 1
    assert overlay.ripples[0][1] >= overlay.motion.start + overlay.motion.duration
    wait_for(lambda: not overlay.ripples)
    overlay.consume_event(event)
    overlay.consume_event(replace(done, phase="failed", code="INTERNAL_ERROR", event="click_failed"))
    overlay.consume_event(done)
    assert not overlay.ripples and overlay.motion is None
    arb.events.append(event)
    wait_for(lambda: overlay.motion is not None)
    arb.dropped = 3
    wait_for(lambda: overlay.motion is None)
    assert win.drawer.dropped == 3
    overlay.consume_event(event)
    arb.data["generation"] = 2
    win.controller.publish()
    overlay.consume_event(event)
    assert overlay.motion is None
    overlay.consume_event(replace(event, generation=2, action_generation=2, workspace_id="old"))
    assert overlay.motion is None


def test_event_filter_capacity_and_guard_toast(make_window):
    win, arb, _, _ = make_window()
    launch(win)
    event = click_event()
    drawer = win.drawer
    drawer.append_events(tuple(replace(event, seq=i) for i in reversed(range(1, 501))))
    blocked = replace(event, seq=501, phase="rejected", event="click_rejected", code="STALE_VIEW")
    arb.events.extend(
        [blocked, replace(blocked, seq=502, phase="discarded"), replace(blocked, seq=503, phase="failed")]
    )
    wait_for(lambda: drawer.events.item(499).data(Qt.ItemDataRole.UserRole).seq == 503)
    assert drawer.events.count() == 500
    assert drawer.events.item(0).data(Qt.ItemDataRole.UserRole).seq == 4
    drawer.filter.options["blocked"].click()
    assert [i for i in range(500) if not drawer.events.item(i).isHidden()] == [497, 498]
    drawer.filter.options["all"].click()
    assert not drawer.events.item(499).isHidden()
    win.overlay.consume_event(blocked)
    assert win.overlay.toast == "已拦截过期或重复使用的画面"


def test_minimize_restore_pin_and_compositor_loss(make_window):
    win, arb, _, log = make_window()
    launch(win)
    before = int(win.winId())
    win.hud.pin.click()
    assert ("above", True) in log and int(win.winId()) == before
    win.showMinimized()
    wait_for(lambda: not win.overlay.isVisible())
    assert win.viewport.blocked
    win.showNormal()
    win.activateWindow()
    wait_for(lambda: win.overlay.isVisible())
    win.host.composite = False
    win._check_overlay()
    assert not win.overlay and win.viewport.blocked
    win.host.clicked.emit()
    wait_for(lambda: not win.viewport.blocked)
    assert arb.takes == ["viewport_click"]


def test_cancel_then_restart_and_reject_repeat(make_window):
    win, arb, wm, log = make_window()
    wm.gate.clear()
    win.viewport.start.click()
    wait_for(lambda: any(isinstance(e, tuple) and e[0] == "launch" for e in log))
    first = win.controller.launch_epoch
    repeat = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier, "", True)
    assert win.eventFilter(win, repeat)
    assert not arb.stops
    win.hud.stop.click()
    wait_for(lambda: bool(arb.stops))
    assert win.controller.launch_epoch > first
    assert win.viewport.parent_xid and not win.viewport.start.isEnabled()
    wm.gate.set()
    wait_for(lambda: win.viewport.start.isEnabled())
    assert arb.executors == [] and wm.handle is None
    launch(win)
    assert len(arb.executors) == 1 and not arb.executors[0].closed


def test_telemetry_and_hidden_human_guard(make_window):
    win, arb, _, _ = make_window()
    launch(win)
    event = click_event()
    overlay = win.overlay
    overlay.consume_event(replace(event, event="observe_ok", action="observe", phase="done"))
    assert overlay.message == "正在观察"
    overlay.consume_event(replace(event, event="type_text_done", text_preview="周五上午", text_length=4))
    assert overlay.message == "输入「周五上午」"
    overlay.consume_event(replace(event, event="type_text_done", text_preview="部分文本", text_length=42))
    assert overlay.message == "输入 42 个字符"
    overlay.consume_event(replace(event, event="press_done", key="Return"))
    assert overlay.message == "Enter"
    win.hud.takeover.click()
    wait_for(lambda: not win.viewport.blocked)
    arb.events.append(
        replace(
            event,
            event="click_rejected",
            phase="rejected",
            code="STALE_GENERATION",
            request_generation=1,
            generation=2,
            state="HUMAN_CONTROL",
        )
    )
    wait_for(lambda: win.hud.notice.isVisible())
    assert "已拦截旧代次动作" in win.hud.notice.text()
    assert not overlay.isVisible() and not overlay.timer.isActive()


def test_offscreen_default_does_not_expose_fake_xid(app):
    host = codex_window.X11Host()
    assert not host.available and not host.supports_overlay()
    with pytest.raises(HostError, match="X11"):
        host.prepare(100, 1024, 680)
    host.close()


def test_entrypoint_reuses_application_and_handles_preset_shutdown(app, monkeypatch):
    host = FakeX11Host(None)
    monkeypatch.setattr(codex_window, "X11Host", lambda parent: host)
    signal = threading.Event()
    signal.set()
    log = host.log
    wm = FakeWorkspaceManager(log)
    arb = FakeArbiter(wm, log)
    assert (
        codex_window.run_codex_ui(
            config=WorkspaceConfig(),
            workspace_manager=wm,
            arbiter=arb,
            mcp_url="local",
            shutdown_event=signal,
        )
        == 0
    )
    assert QApplication.instance() is app
    assert arb.unsubscribed and arb.stops == ["window_closed"]
    assert log.index("unsubscribe") < log.index("ungrab") < log.index("release") < log.index("close")


def test_frameless_hud_at_compact_width(make_window):
    win, arb, _, _ = make_window(overlay_enabled=False)
    assert win.windowFlags() & Qt.WindowType.FramelessWindowHint
    assert not win.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    assert not win.centralWidget().glass
    win.resize(512, 406)
    hud = win.hud
    for state in State:
        arb.data.update(state=state)
        win.controller.publish()
        QTest.qWait(10)
        assert hud.height() == 48 and win.width() == 512
        assert hud.status.width() >= hud.status.sizeHint().width()
        assert hud.pin.width() == hud.drawer.width() == hud.pin.height() == 28
        assert hud.keycap.isVisible() == (state != State.STOPPED)
        if state != State.STOPPED:
            assert hud.keycap.text() == ("Ctrl+Shift+Esc" if state == State.HUMAN_CONTROL else "Esc 急停")
            assert hud.keycap.width() >= hud.keycap.sizeHint().width()
            assert hud.readout.geometry().right() < min(b.x() for b in hud.buttons if b.isVisible())
    hud.minimize_dot.click()
    wait_for(win.isMinimized)
    win.showNormal()
    hud.close_dot.click()
    wait_for(lambda: win.released)


@pytest.mark.parametrize("overlay,human", [(True, True), (False, True), (False, False)])
def test_guard_notice_never_moves_or_scrolls_viewport(make_window, overlay, human):
    win, arb, _, _ = make_window(overlay_enabled=overlay)
    view = win.viewport
    win.resize(
        *codex_window.ViewportTransform.from_dpr(1024, 680, win.devicePixelRatioF()).window_size(glass=False)
    )
    launch(win)
    if human:
        win.hud.takeover.click()
        wait_for(lambda: not view.blocked)
    QTest.qWait(40)
    before = view.geometry(), view.global_content_rect()
    assert before[1].size() == view.surface.size()
    arb.events.append(
        replace(
            click_event(),
            event="click_rejected",
            phase="rejected",
            code="STALE_GENERATION",
            state=arb.data["state"],
            generation=arb.data["generation"],
        )
    )
    wait_for(win.hud.notice.isVisible)
    assert "已拦截" in win.hud.notice.text()
    assert win.hud.layout().indexOf(win.hud.notice) == -1
    assert win.hud.rect().contains(win.hud.notice.geometry())
    assert not win.hud.readout.isVisible()
    for visible in (True, False):
        if not visible:
            win.hud._expiry.start(1)
        QTest.qWait(40)
        assert win.hud.notice.isVisible() == visible
        after = view.geometry(), view.global_content_rect()
        assert after[1].y() == before[1].y()
        assert after == before
        for bar in (view.scroll.verticalScrollBar(), view.scroll.horizontalScrollBar()):
            assert not bar.isVisible() and bar.maximum() == 0


def test_ime_warning_floats_without_reflow_and_handback_resets_ime(make_window):
    win, arb, wm, _ = make_window()
    wm.ime_warning = "拼音输入法不可用，已回退英文输入"
    assert arb.reset_ime == wm.reset_input_method_for_agent
    view = win.viewport
    before = view.geometry()
    launch(win)
    assert win.hud.notice.isVisible() and win.hud.notice.text() == wm.ime_warning
    assert win.hud.layout().indexOf(win.hud.notice) == -1
    assert view.geometry() == before
    content = view.global_content_rect()
    win.hud._expiry.start(1)
    wait_for(lambda: not win.hud.notice.isVisible())
    assert view.geometry() == before and view.global_content_rect() == content
    win.hud.takeover.click()
    wait_for(lambda: not view.blocked)
    win.hud.handback.click()
    wait_for(lambda: win.frame.state == State.AGENT_RUNNING)
    assert wm.ime_resets == [1.5]


def test_loading_then_exit_before_attach_and_retry(make_window):
    win, arb, wm, log = make_window()
    view = win.viewport
    wm.gate.clear()
    wm.exit_early = True
    view.start.click()
    wait_for(lambda: any(isinstance(e, tuple) and e[0] == "launch" for e in log))
    assert ("token", 1) in log
    assert log.index(("token", 1)) < log.index(("launch", "mousepad", win.config.app_url, 12345678))
    assert view.loading.isVisible() and view.loading_orb.timer.isActive()
    assert not view.scroll.isVisible() and not view.surface.isVisible()
    assert view.parent_xid and not view.workspace_id
    wm.gate.set()
    wait_for(view.start.isEnabled)
    assert arb.bindings == [(1, "ws-test")]
    assert view.welcome.isVisible() and view.error.isVisible()
    assert "Xephyr" in view.error.text() and "重试" in view.start.text()
    assert not arb.executors and wm.handle is None
    assert log.index("reaped") < log.index("release")
    win.controller.publish(force=True)
    assert view.error.isVisible()
    wm.exit_early = False
    launch(win)
    assert arb.commits == [2]
    assert view.scroll.isVisible() and not view.error.isVisible()


def test_exit_during_attach_never_binds_dead_surface(make_window):
    win, arb, wm, _ = make_window()
    bound = []
    win.controller.workspaceStarted.connect(bound.append)
    arb.attach_gate.clear()
    win.viewport.start.click()
    wait_for(lambda: bool(arb.executors))
    wm.handle.exited.set()
    arb.attach_gate.set()
    wait_for(lambda: win.viewport.error.isVisible())
    assert arb.stops == ["xephyr_exited"] and not bound
    assert arb.executors[0].closed and wm.handle is None
    assert win.viewport.start.isEnabled()


@pytest.mark.parametrize("close", [False, True])
def test_cancel_between_authorization_and_attach_never_commits(make_window, monkeypatch, close):
    win, arb, wm, _ = make_window()
    # Park the launch after its last cancel check and occupy the only stop
    # worker. The arbiter checks the token only after the GUI call returns.
    entered = threading.Barrier(2, timeout=4)
    resume = threading.Barrier(2, timeout=4)
    allow_stop = threading.Event()
    attach = arb.attach_workspace
    responses = []

    def delayed_attach(*args, **kwargs):
        entered.wait()
        resume.wait()
        response = attach(*args, **kwargs)
        responses.append(response)
        return response

    monkeypatch.setattr(arb, "attach_workspace", delayed_attach)
    blocker = win.controller._emergency.submit(allow_stop.wait, 4)
    try:
        win.viewport.start.click()
        entered.wait()
        assert arb.bindings == [(1, "ws-test")]
        if close:
            win.close()
        else:
            win.hud.stop.click()
        assert arb.cancelled == [1] and win.controller.stopping
        assert win.viewport.parent_xid and win.viewport.blocked
        resume.wait()
        wait_for(lambda: not win.controller.starting)
        assert not blocker.done() and not arb.stops
        assert len(responses) == 1 and not responses[0].ok and responses[0].code == "STOPPED"
    finally:
        allow_stop.set()
    wait_for((lambda: win.released) if close else win.viewport.start.isEnabled)
    assert arb.stops == ["window_closed" if close else "ui_stop"]
    assert not arb.commits and arb.data["state"] == "STOPPED"
    assert arb.executors[0].closed and wm.handle is None
    assert not win.viewport.error.isVisible()


def test_attach_rejected_and_legacy_signature(make_window, monkeypatch):
    win, arb, wm, _ = make_window()
    original = arb.attach_workspace
    monkeypatch.setattr(arb, "begin_launch_token", None)
    monkeypatch.setattr(arb, "bind_launch_workspace", None)
    monkeypatch.setattr(arb, "cancel_launch_token", None)

    def legacy(workspace_id, executor, *, display_str):
        return original(workspace_id, executor, display_str=display_str, launch_token=arb.token)

    def reject(workspace_id, executor, *, display_str):
        arb.executors.append(executor)
        return SimpleNamespace(ok=False, message="挂载拒绝")

    monkeypatch.setattr(arb, "attach_workspace", reject)
    win.viewport.start.click()
    wait_for(win.viewport.error.isVisible)
    assert arb.executors[0].closed and wm.handle is None
    assert "挂载拒绝" in win.viewport.error.text()
    monkeypatch.setattr(arb, "attach_workspace", legacy)
    launch(win)
    assert arb.data["display"] == ":99"


@pytest.mark.parametrize("failures", [1, 2, 3])
def test_close_confirms_cleanup_before_releasing_parent(make_window, failures, capsys):
    win, arb, wm, log = make_window()
    launch(win)
    wm.cleanup_failures = failures
    notices = []
    win.controller.operationFailed.connect(lambda name, text: notices.append((name, text)))
    win.close()
    wait_for(lambda: win.controller.closed)
    assert wm.cleanup_calls == min(failures + 1, 3)
    assert len(notices) == failures
    assert all(name == "stop" and "清理失败" in text for name, text in notices)
    if failures == 3:
        assert wm.handle and wm.last_residual_pids == [1234]
        assert not win.released and "release" not in log
        assert win.viewport.parent_xid and win.viewport.blocked
        assert win._cleanup_warning.isVisible()
        assert "1234" in win._cleanup_warning.text() and "清理失败" in capsys.readouterr().err
        win._cleanup_warning.accept()
    else:
        assert wm.handle is None and not wm.last_residual_pids
        assert log.index("reaped") < log.index("release")
    wait_for(lambda: win.released)
    assert arb.unsubscribed


def test_cleanup_flag_alone_requires_retry_even_if_handle_cleared(make_window, monkeypatch):
    win, arb, wm, _ = make_window()
    launch(win)
    stop = arb.emergency_stop

    def cleanup(reason):
        response = stop(reason)
        response.data["cleanup_ok"] = False
        arb.data.update(cleanup_ok=False, cleanup_error="回收未确认")
        return response

    monkeypatch.setattr(arb, "emergency_stop", cleanup)
    win.close()
    wait_for(lambda: win.released)
    assert wm.handle is None and arb.stops == ["window_closed"]
    assert len(arb.retry_timeouts) == 1 and 0 < arb.retry_timeouts[0] <= 8.0
    assert arb.snapshot()["cleanup_ok"] and not win.controller.cleanup_error


@pytest.mark.parametrize(
    "reason,problem,detail",
    [
        ("handoff_timeout", "flag", "清理超时"),
        ("handback_failed", "handle", "工作区仍在运行"),
        ("xephyr_exited", "pids", "残留 PID 5678"),
    ],
)
def test_external_stop_offers_cleanup_without_ui_future(make_window, reason, problem, detail):
    win, arb, wm, log = make_window()
    launch(win)
    arb.executors[-1].close()
    arb.data.update(state="STOPPED", stop_reason=reason, generation=2)
    if problem != "handle":
        wm.handle = None
    if problem == "flag":
        arb.data.update(cleanup_ok=False, cleanup_error=detail)
    if problem == "pids":
        wm.last_residual_pids = [5678]
    assert not win.controller.can_start(arb.snapshot())
    win.controller.publish()
    assert not win.controller.stopping and not arb.stops
    assert win.viewport.blocked and win.viewport.parent_xid and "release" not in log
    assert not win.viewport.start.isEnabled() and win.hud.start.isHidden()
    assert win.hud.stop.isVisible() and win.hud.stop.isEnabled()
    assert win.hud.stop.text() == "重试清理" and detail in win.hud.stop.toolTip()
    win.hud.stop.click()
    wait_for(win.viewport.start.isEnabled)
    assert len(arb.retry_timeouts) == 1 and 0 < arb.retry_timeouts[0] <= 8
    assert not arb.stops and wm.handle is None and not wm.last_residual_pids
    assert not win.controller.cleanup_error and win.hud.stop.isHidden()
    assert win.hud.start.isVisible() and win.hud.start.isEnabled()
    assert log.index("reaped") < log.index("release")
    launch(win)


def test_snapshot_recovery_reenables_start_only_when_all_residuals_are_gone(make_window):
    win, arb, wm, _ = make_window()
    arb.data.update(cleanup_ok=False, cleanup_error="进程回收失败")
    wm.last_residual_pids = [6789]
    wait_for(win.hud.stop.isVisible)
    arb.data.update(cleanup_ok=True, cleanup_error="")
    win.controller.publish()
    assert "6789" in win.controller.cleanup_error
    assert win.hud.stop.isEnabled() and not win.viewport.start.isEnabled()
    wm.last_residual_pids = []
    wait_for(win.viewport.start.isEnabled)
    assert not win.controller.cleanup_error and win.hud.stop.isHidden()
    assert not arb.retry_timeouts


def test_legacy_future_only_error_survives_refresh_until_successful_cleanup(make_window, monkeypatch):
    win, arb, wm, _ = make_window()
    launch(win)
    arb.legacy_snapshot = True
    stop = wm.stop_all

    def failed_retry(reason, *, timeout_sec):
        stop(reason, timeout_sec=timeout_sec)
        return {"cleanup_ok": False, "cleanup_error": "回收未确认"}

    monkeypatch.setattr(arb, "retry_cleanup", None)
    monkeypatch.setattr(wm, "stop_all", failed_retry)
    win.hud.stop.click()
    wait_for(lambda: not win.controller.stopping)
    win.controller.publish(force=True)
    assert win.hud.stop.isVisible() and win.hud.stop.text() == "重试清理"
    assert not win.viewport.start.isEnabled() and "回收未确认" in win.controller.cleanup_error
    monkeypatch.setattr(wm, "stop_all", stop)
    win.hud.stop.click()
    wait_for(win.viewport.start.isEnabled)
    assert not win.controller.cleanup_error and not win.hud.notice.isVisible()


@pytest.mark.parametrize("legacy", [False, True])
def test_close_retries_share_one_deadline_with_initial_stop(make_window, monkeypatch, legacy):
    win, arb, wm, _ = make_window()
    launch(win)
    now = [100.0]
    monkeypatch.setattr(controller, "monotonic", lambda: now[0])
    original = wm.stop_all
    wm.cleanup_failures = 2

    def stop_all(reason, *, timeout_sec=None):
        now[0] += 2.5
        return original(reason, timeout_sec=timeout_sec)

    monkeypatch.setattr(wm, "stop_all", stop_all)
    if legacy:
        monkeypatch.setattr(arb, "retry_cleanup", None)
        arb.legacy_snapshot = True
    win.close()
    wait_for(lambda: win.released)
    assert wm.cleanup_timeouts == [None, 5.5, 3.0]
    assert arb.retry_timeouts == ([] if legacy else [5.5, 3.0])
    assert not win.controller.cleanup_error


def test_close_during_cleanup_does_not_reset_expired_budget(make_window, monkeypatch):
    win, arb, wm, _ = make_window()
    arb.data.update(cleanup_ok=False, cleanup_error="待回收")
    win.controller.publish()
    gate = threading.Event()
    original = arb.retry_cleanup
    now = [100.0]
    monkeypatch.setattr(controller, "monotonic", lambda: now[0])
    wm.cleanup_failures = 1

    def retry(*, timeout_sec):
        response = original(timeout_sec=timeout_sec)
        assert gate.wait(4)
        return response

    monkeypatch.setattr(arb, "retry_cleanup", retry)
    try:
        win.hud.stop.click()
        wait_for(lambda: bool(arb.retry_timeouts))
        now[0] += 7
        win.close()
        now[0] += 1
    finally:
        gate.set()
    wait_for(lambda: win._cleanup_warning is not None)
    assert arb.retry_timeouts == [8.0] and not arb.stops
    assert "已重试" not in win._cleanup_warning.text()
    win._cleanup_warning.accept()
    wait_for(lambda: win.released)


def test_close_bounds_even_a_stuck_legacy_cleanup(make_window, monkeypatch):
    win, arb, wm, _ = make_window()
    wm.last_residual_pids = [4321]
    gate = threading.Event()
    entered = threading.Event()
    monkeypatch.setattr(controller, "CLEANUP_TIMEOUT_SEC", 0.15)
    monkeypatch.setattr(arb, "retry_cleanup", None)

    def stuck(reason):
        entered.set()
        gate.wait(4)

    monkeypatch.setattr(wm, "stop_all", stuck)
    try:
        win.close()
        wait_for(lambda: win._cleanup_warning is not None, timeout=1000)
        assert entered.is_set() and not win.released
        assert "清理超时" in win._cleanup_warning.text() and "4321" in win._cleanup_warning.text()
        win._cleanup_warning.accept()
        wait_for(lambda: win.released)
    finally:
        gate.set()


def test_hotkey_grab_follows_launch_and_stop(make_window):
    win, arb, wm, log = make_window()
    assert ("toplevel", int(win.winId())) in log
    assert ("grab", True) not in log
    wm.gate.clear()
    win.viewport.start.click()
    assert arb.data["state"] == "STOPPED" and ("grab", True) in log
    wm.gate.set()
    wait_for(lambda: win.viewport.workspace_id)
    win.controller.publish(force=True)
    assert log.count(("grab", True)) == 1
    win.hud.stop.click()
    wait_for(lambda: ("grab", False) in log)
    wait_for(win.viewport.start.isEnabled)
    assert log.count(("grab", False)) == 1
    launch(win)
    assert log.count(("grab", True)) == 2


def test_partial_x11_grab_failure_rolls_back_every_modifier(app):
    from Xlib import XK, X, error

    from collab_os.ui.x11_host import X11Host

    class Top:
        conflict = True

        def __init__(self):
            self.masks = set()
            self.rollbacks = 0

        def grab_key(self, key, mask, *_args, onerror):
            if self.conflict and mask == X.ControlMask | X.ShiftMask | X.LockMask:
                onerror(RuntimeError("BadAccess"), None)
            else:
                self.masks.add(mask)

        def ungrab_key(self, key, mask, *, onerror):
            assert key == 9 and mask == X.AnyModifier
            self.rollbacks += 1
            self.masks.clear()

    top = Top()
    host = X11Host()
    host.X, host.XK, host.errors = X, XK, error
    host._screen = SimpleNamespace(root=SimpleNamespace(id=1))
    host._display = SimpleNamespace(
        create_resource_object=lambda kind, xid: top,
        keysym_to_keycode=lambda key: 9 if key == XK.XK_Escape else 77,
        get_modifier_mapping=lambda: [[], [], [], [], [77]],
        sync=lambda: None,
        flush=lambda: None,
        pending_events=lambda: 0,
        close=lambda: None,
    )
    assert not host.register_toplevel(1)
    assert host.register_toplevel(2) and not top.masks
    assert not host.set_escape_grab_enabled(True)
    assert not top.masks and top.rollbacks == 1 and host._key is None
    top.conflict = False
    assert host.set_escape_grab_enabled(True)
    assert len(top.masks) == 4
    assert host.set_escape_grab_enabled(False)
    assert not top.masks and top.rollbacks == 2
    host.close()


def test_glass_shell_alpha_and_live_compositor_fallback(make_window, monkeypatch):
    # Exercise real translucent Qt painting without pretending to have an XID.
    monkeypatch.setattr(codex_window, "QGuiApplication", SimpleNamespace(platformName=lambda: "xcb"))
    win, _, _, _ = make_window()
    win.resize(558, 434)
    QTest.qWait(30)
    assert win.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    assert win.hud.y() == 14 and win.centralWidget().glass
    xid = int(win.winId())
    image = win.grab().toImage()
    dpr = image.devicePixelRatio()

    def pixel(y):
        return image.pixelColor(round(249 * dpr), round(y * dpr))

    assert pixel(0).alpha() == 0
    assert 0 < pixel(5).alpha() < pixel(12).alpha() < 100
    assert pixel(23).getRgb() == (16, 18, 24, 242)
    assert pixel(14).red() > pixel(419).red() > pixel(23).red()
    win.host.composite = False
    win._check_overlay()
    image = win.grab().toImage()
    assert pixel(0).getRgb() == (16, 18, 24, 255)
    assert not win.centralWidget().glass and int(win.winId()) == xid


def test_fog_fades_to_transparent_and_hover_settles(make_window):
    from PySide6.QtGui import QImage, QPainter

    win, _, _, _ = make_window()
    launch(win)
    overlay = win.overlay
    image = QImage(overlay.size(), QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as painter:
        overlay._fog(painter)
    x, y = image.width() // 2, image.height() // 2
    for dx, dy in ((1, 0), (0, 1), (-1, 0), (0, -1)):
        start_x = 0 if dx == 1 else image.width() - 1 if dx == -1 else x
        start_y = 0 if dy == 1 else image.height() - 1 if dy == -1 else y
        alpha = [image.pixelColor(start_x + dx * i, start_y + dy * i).alpha() for i in (0, 4, 10, 16)]
        assert 47 <= alpha[0] <= 52 and alpha[0] > alpha[1] > alpha[2] > alpha[3] == 0
    overlay.enterEvent(None)
    wait_for(lambda: overlay._hover_level == 1 and not overlay.timer.isActive())
    overlay.leaveEvent(None)
    wait_for(lambda: overlay._hover_level == 0 and not overlay.timer.isActive())


def test_failed_stop_keeps_parent_and_allows_manual_cleanup(make_window):
    win, _, wm, log = make_window()
    launch(win)
    wm.cleanup_failures = 3
    win.hud.stop.click()
    wait_for(lambda: not win.controller.stopping)
    assert "release" not in log and win.viewport.blocked
    assert not win.viewport.start.isEnabled()
    assert win.hud.stop.isVisible() and win.hud.stop.text() == "重试清理"
    win.hud.stop.click()
    wait_for(win.viewport.start.isEnabled)
    assert log.index("reaped") < log.index("release")
    assert not win.controller.cleanup_error and not wm.last_residual_pids


def test_title_drag_uses_system_move_then_manual_fallback(make_window, monkeypatch):
    win, _, _, _ = make_window()
    origin = win.pos()
    point = QPoint(250, 24)
    delta = QPoint(21, 13)
    calls = []

    def start_move():
        calls.append(True)
        return len(calls) == 1

    monkeypatch.setattr(win.windowHandle(), "startSystemMove", start_move)
    for expected in (origin, origin + delta):
        QTest.mousePress(win.hud, Qt.MouseButton.LeftButton, pos=point)
        QTest.mouseMove(win.hud, point + delta)
        QTest.mouseRelease(win.hud, Qt.MouseButton.LeftButton, pos=point + delta)
        assert win.pos() == expected
    assert len(calls) == 2


@pytest.mark.parametrize("glass", [False, True])
def test_resize_strips_exclude_buttons_and_workspace(make_window, monkeypatch, glass):
    if glass:
        monkeypatch.setattr(codex_window, "QGuiApplication", SimpleNamespace(platformName=lambda: "xcb"))
    win, _, _, _ = make_window(overlay_enabled=glass)
    assert win.centralWidget().glass == glass
    launch(win)
    w, h = win.width(), win.height()
    assert win._resize_edges(QPoint(7, 7)) == Qt.Edge.LeftEdge | Qt.Edge.TopEdge
    assert win._resize_edges(QPoint(w - 8, h - 8)) == Qt.Edge.RightEdge | Qt.Edge.BottomEdge
    for pos in (QPoint(8, 8), QPoint(w - 9, h - 9), QPoint(-1, 10), QPoint(20, h)):
        assert not win._resize_edges(pos)
    for widget in (win.viewport, win.hud.close_dot, win.hud.minimize_dot, *win.hud.buttons):
        if widget.isVisible():
            for point in (widget.rect().topLeft(), widget.rect().bottomRight()):
                assert not win._resize_edges(widget.mapTo(win, point))
    for show in (win.showMaximized, win.showFullScreen):
        show()
        assert not win._resize_edges(QPoint(7, 7))


@pytest.mark.parametrize("native", [True, False])
def test_eight_way_resize_dispatch_and_fixed_surface(make_window, monkeypatch, native):
    win, arb, wm, log = make_window(overlay_enabled=False)
    win.setGeometry(26, 28, 680, 500)
    launch(win)
    initial = win.geometry()
    width, height = initial.width(), initial.height()
    surface = win.viewport.surface
    embedded = int(surface.winId()), surface.size(), win.viewport.resolution
    calls = []

    def resize(edges):
        calls.append(edges)
        return native

    monkeypatch.setattr(win.windowHandle(), "startSystemResize", resize)
    left, right, top, bottom = Qt.Edge.LeftEdge, Qt.Edge.RightEdge, Qt.Edge.TopEdge, Qt.Edge.BottomEdge
    cursor = Qt.CursorShape
    for edges, shape in [
        (left, cursor.SizeHorCursor),
        (right, cursor.SizeHorCursor),
        (top, cursor.SizeVerCursor),
        (bottom, cursor.SizeVerCursor),
        (left | top, cursor.SizeFDiagCursor),
        (right | top, cursor.SizeBDiagCursor),
        (left | bottom, cursor.SizeBDiagCursor),
        (right | bottom, cursor.SizeFDiagCursor),
    ]:
        win.setGeometry(initial)
        x = 5 if edges & left else width - 5 if edges & right else width // 2
        y = 5 if edges & top else height - 5 if edges & bottom else height // 2
        point = QPoint(x, y)
        assert win._resize_edges(point) == edges
        # The virtual desktop at DPR 2 can be smaller than our minimum
        # window width. Dispatch via QWindow even for off-desktop edges.
        target = win.windowHandle()
        QTest.mouseMove(target, point)
        assert win.cursor().shape() == shape
        QTest.mousePress(target, Qt.MouseButton.LeftButton, pos=point)
        assert calls == [edges] and win.hud._drag_offset is None
        calls.clear()
        delta = QPoint(11 if edges & left else -11, 13 if edges & top else -13)
        destination = target.mapToGlobal(point + delta)
        QTest.mouseMove(target, point + delta)
        QTest.mouseRelease(target, Qt.MouseButton.LeftButton, pos=target.mapFromGlobal(destination))
        expected = initial.adjusted(
            11 if edges & left else 0,
            13 if edges & top else 0,
            -11 if edges & right else 0,
            -13 if edges & bottom else 0,
        )
        assert win.geometry() == (initial if native else expected)
        assert win._resize_drag is None
        QTest.mouseMove(target, QPoint(200, 24))
        assert win.cursor().shape() == cursor.ArrowCursor
        assert (int(surface.winId()), surface.size(), win.viewport.resolution) == embedded
    assert wm.handle and (wm.handle.screen_width, wm.handle.screen_height) == (1024, 680)
    assert log.count(("parent", 1024, 680)) == 1 and not arb.takes and not arb.stops


def test_manual_resize_clamps_size_and_anchors_opposite_corner(make_window, monkeypatch):
    win, _, _, _ = make_window(overlay_enabled=False)
    win.setMinimumSize(550, 420)
    win.setGeometry(40, 40, 700, 510)
    monkeypatch.setattr(win.windowHandle(), "startSystemResize", None)
    for top_left in (True, False):
        initial = win.geometry()
        point = QPoint(5, 5) if top_left else win.rect().bottomRight() - QPoint(4, 4)
        delta = QPoint(300, 200) if top_left else QPoint(-300, -200)
        QTest.mousePress(win, Qt.MouseButton.LeftButton, pos=point)
        QTest.mouseMove(win, point + delta)
        QTest.mouseRelease(win, Qt.MouseButton.LeftButton, pos=point + delta)
        assert win.size() == win.minimumSize()
        if top_left:
            assert win.geometry().bottomRight() == initial.bottomRight()
        else:
            assert win.geometry().topLeft() == initial.topLeft()
        win.setGeometry(initial)


def test_close_event_revokes_launch_token_before_x11_grab_release(make_window, monkeypatch):
    win, arb, wm, _ = make_window()
    order = []
    orig_cancel = arb.cancel_launch_token
    orig_grab = win.host.set_escape_grab_enabled

    def track_cancel(token=None):
        order.append("cancel_token")
        return orig_cancel(token)

    def track_grab(enabled):
        if not enabled:
            order.append("disable_grab")
        return orig_grab(enabled)

    monkeypatch.setattr(arb, "cancel_launch_token", track_cancel)
    monkeypatch.setattr(win.host, "set_escape_grab_enabled", track_grab)
    wm.gate.clear()
    win.viewport.start.click()
    wait_for(lambda: win.controller.starting)
    win.close()
    wm.gate.set()
    wait_for(lambda: win.released)
    assert "cancel_token" in order and "disable_grab" in order
    assert order.index("cancel_token") < order.index("disable_grab")


def test_late_cancelled_launch_still_runs_rollback_after_shutdown_budget_expires(make_window, monkeypatch):
    win, arb, wm, log = make_window()
    monkeypatch.setattr(controller, "CLEANUP_TIMEOUT_SEC", 0.05)
    wm.gate.clear()
    win.viewport.start.click()
    wait_for(lambda: win.controller.starting)
    win.close()
    time.sleep(0.12)
    wm.gate.set()
    wait_for(lambda: not win.controller.starting)
    assert wm.handle is None
    assert "reaped" in log
    wait_for(lambda: win.released or win._cleanup_warning is not None)
    if win._cleanup_warning is not None:
        win._cleanup_warning.accept()
    wait_for(lambda: win.released)


def test_pending_cleanup_without_residual_pids_blocks_start_and_exposes_retry(make_window, monkeypatch):
    win, arb, wm, _ = make_window()
    pending = [True]
    monkeypatch.setattr(wm, "has_pending_cleanup", lambda: pending[0], raising=False)
    wm.last_residual_pids = []
    win.controller.publish(force=True)
    assert not win.viewport.start.isEnabled()
    assert win.hud.stop.isVisible() and win.hud.stop.text() == "重试清理"
    pending[0] = False
    win.controller.publish(force=True)
    assert win.viewport.start.isEnabled() and win.hud.stop.isHidden()


def test_status_announcer_politeness_dedupe_and_fallback(app, monkeypatch):
    from PySide6.QtGui import QAccessible
    from PySide6.QtWidgets import QWidget

    from collab_os.ui import a11y

    recorded = []

    def capture(event):
        recorded.append(
            (
                event.object(),
                event.type(),
                event.message() if hasattr(event, "message") else None,
                event.politeness() if hasattr(event, "politeness") else None,
            )
        )

    monkeypatch.setattr(QAccessible, "updateAccessibility", capture)
    now = [10.0]
    target = QWidget()
    announcer = a11y.StatusAnnouncer(target, cooldown_ms=500, clock=lambda: now[0])

    assert not announcer.announce("   ")
    assert announcer.announce_polite("工作区  就绪")
    assert not announcer.announce_polite("工作区 就绪")  # deduplicated within cooldown
    assert announcer.announce_assertive("工作区 就绪")  # assertive escalation allowed
    now[0] += 0.6
    assert announcer.announce_polite("工作区 就绪")  # allowed after cooldown

    assert len(recorded) == 3
    assert recorded[0] == (
        target,
        QAccessible.Event.Announcement,
        "工作区 就绪",
        QAccessible.AnnouncementPoliteness.Polite,
    )
    assert recorded[1] == (
        target,
        QAccessible.Event.Announcement,
        "工作区 就绪",
        QAccessible.AnnouncementPoliteness.Assertive,
    )
    assert recorded[2][3] == QAccessible.AnnouncementPoliteness.Polite

    # Fallback when QAccessibleAnnouncementEvent is unavailable
    recorded.clear()
    monkeypatch.setattr(a11y, "QAccessibleAnnouncementEvent", None)
    now[0] += 1.0
    assert announcer.announce_polite("状态更新")
    assert announcer.announce_assertive("已拦截动作")
    assert recorded == [
        (target, QAccessible.Event.NameChanged, None, None),
        (target, QAccessible.Event.Alert, None, None),
    ]
    target.deleteLater()


def test_hud_accessible_metadata_and_unelided_notice(make_window, monkeypatch):
    from PySide6.QtGui import QAccessible

    recorded = []

    def capture(event):
        if event.type() == QAccessible.Event.Announcement:
            recorded.append((event.object(), event.message(), event.politeness()))

    monkeypatch.setattr(QAccessible, "updateAccessibility", capture)
    win, arb, _, _ = make_window(overlay_enabled=False)
    win.resize(512, 406)

    # Stopped state
    assert win.hud.start.accessibleName() == "启动工作区"
    assert "启动" in win.hud.start.accessibleDescription()

    # Running state -> Esc shortcut + polite state announcement
    recorded.clear()
    arb.data["state"] = "AGENT_RUNNING"
    win.controller.publish()
    assert win.hud.stop.accessibleName() == "急停"
    assert "Esc" in win.hud.stop.accessibleDescription()
    assert "Ctrl+Shift+Esc" not in win.hud.stop.accessibleDescription()
    assert win.hud.takeover.accessibleName() == "接管工作区"
    assert win.hud.takeover.accessibleDescription()
    assert (win, "智能体正在操作", QAccessible.AnnouncementPoliteness.Polite) in recorded

    # Human control -> Ctrl+Shift+Esc shortcut + polite state announcement
    recorded.clear()
    arb.data["state"] = "HUMAN_CONTROL"
    win.controller.publish()
    assert win.hud.stop.accessibleName() == "急停"
    assert "Ctrl+Shift+Esc" in win.hud.stop.accessibleDescription()
    assert win.hud.handback.accessibleName() == "交还给智能体"
    assert win.hud.handback.accessibleDescription()
    assert (win, "你已接管控制权", QAccessible.AnnouncementPoliteness.Polite) in recorded

    # Cleanup failed state -> retry cleanup metadata + assertive announcement
    recorded.clear()
    win.hud.set_state(State.STOPPED, can_start=False, cleanup_error="残留进程 PID 1234")
    assert win.hud.stop.accessibleName() == "重试清理"
    assert "残留进程 PID 1234" in win.hud.stop.accessibleDescription()
    assert "残留进程 PID 1234" in win.hud.start.accessibleDescription()
    assert any(
        obj is win
        and "残留进程 PID 1234" in msg
        and pol == QAccessible.AnnouncementPoliteness.Assertive
        for obj, msg, pol in recorded
    )

    # Long notice gets visually elided but stores full unelided text in accessibleName & announces assertively
    recorded.clear()
    long_notice = "已拦截过期或重复使用的画面，请先重新观察工作区后再发起新的操作请求以保障人工修改安全"
    win.hud.notify(long_notice)
    assert win.hud.notice.accessibleName() == long_notice
    assert win.hud.notice.text() != long_notice
    assert (win, long_notice, QAccessible.AnnouncementPoliteness.Assertive) in recorded
    win.hud.clear_notice()
    assert win.hud.notice.accessibleName() == ""


def test_overlay_announcements_route_through_codex_window_without_focus(make_window, monkeypatch):
    from PySide6.QtGui import QAccessible

    recorded = []

    def capture(event):
        if event.type() == QAccessible.Event.Announcement:
            recorded.append((event.object(), event.message(), event.politeness()))

    monkeypatch.setattr(QAccessible, "updateAccessibility", capture)
    win, arb, _, _ = make_window()
    launch(win)
    overlay = win.overlay
    assert overlay is not None and overlay.isVisible()
    assert bool(overlay.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
    assert overlay.focusPolicy() == Qt.FocusPolicy.NoFocus

    # Blocked event while overlay is visible: HudPill.notify is skipped, overlay still announces assertively on win
    recorded.clear()
    blocked = replace(click_event(), seq=10, phase="rejected", event="click_rejected", code="STALE_VIEW")
    arb.events.append(blocked)
    wait_for(lambda: overlay.toast == "已拦截过期或重复使用的画面")
    assert win.hud.notice.isHidden()
    assert (
        win,
        "已拦截过期或重复使用的画面",
        QAccessible.AnnouncementPoliteness.Assertive,
    ) in recorded

    # Failed event also announces assertively on win
    recorded.clear()
    failed = replace(click_event(), seq=11, phase="failed", event="click_failed", code="INTERNAL_ERROR")
    overlay.consume_event(failed)
    assert (
        win,
        "操作未完成 · INTERNAL_ERROR",
        QAccessible.AnnouncementPoliteness.Assertive,
    ) in recorded

    # Handoff state transition announces politely on win
    recorded.clear()
    overlay.set_control_state(State.HANDOFF_PENDING)
    assert (win, "正在交接…", QAccessible.AnnouncementPoliteness.Polite) in recorded


def test_inspector_drawer_a11y_flow_ledger_and_events(make_window, monkeypatch):
    from PySide6.QtGui import QAccessible
    from PySide6.QtWidgets import QListWidget

    from collab_os.ui.inspector_drawer import FIELDS

    a11y_events = []

    def capture(event):
        a11y_events.append((event.object(), event.type()))

    monkeypatch.setattr(QAccessible, "updateAccessibility", capture)
    win, arb, _, _ = make_window(overlay_enabled=False)
    drawer = win.drawer

    # _Flow accessible name, focus policy, description, and updateAccessibility on every ControlState change
    assert drawer.flow.accessibleName() == "控制权流转状态轨"
    assert drawer.flow.focusPolicy() == Qt.FocusPolicy.TabFocus
    assert "停止" in drawer.flow.accessibleDescription()

    for state, short in (
        (State.IDLE, "就绪"),
        (State.AGENT_RUNNING, "智能体"),
        (State.HANDOFF_PENDING, "交接中"),
        (State.HUMAN_CONTROL, "人工"),
        (State.STOPPED, "停止"),
    ):
        a11y_events.clear()
        arb.data["state"] = state.value
        win.controller.publish()
        assert short in drawer.flow.accessibleDescription()
        assert (drawer.flow, QAccessible.Event.DescriptionChanged) in a11y_events

    # All 11 ledger _Value widgets and self.processes paired via setBuddy and setAccessibleName
    expected_fields = (*FIELDS, "MCP URL")
    assert len(expected_fields) == 11
    for field in expected_fields:
        label = drawer.labels[field]
        widget = drawer.values[field]
        assert label.buddy() is widget
        assert widget.accessibleName() == field
    assert drawer._card_labels["受管进程组"].buddy() is drawer.processes
    assert drawer.processes.accessibleName() == "受管进程组"

    # self.events uses SingleSelection, accepts keyboard focus, and exposes full item metadata
    assert drawer.events.selectionMode() == QListWidget.SelectionMode.SingleSelection
    assert drawer.events.focusPolicy() == Qt.FocusPolicy.StrongFocus
    assert drawer._card_labels["实时事件"].buddy() is drawer.events
    assert drawer.events.accessibleName() == "实时事件"

    ev = replace(
        click_event(),
        seq=42,
        generation=3,
        phase="rejected",
        event="click_rejected",
        code="STALE_VIEW",
        reason="view_already_consumed",
    )
    drawer.append_events((ev,))
    item = drawer.events.item(0)
    drawer.events.setCurrentItem(item)
    assert drawer.events.currentItem() is item
    accessible_text = item.data(Qt.ItemDataRole.AccessibleTextRole)
    accessible_desc = item.data(Qt.ItemDataRole.AccessibleDescriptionRole)
    for token in ("拦截", "click_rejected", "STALE_VIEW", "view_already_consumed", "#42", "gen 3"):
        assert token in accessible_text
        assert token in accessible_desc

