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

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QRect, Qt, Signal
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
        )
        if self.exit_early:
            self.handle.exited.set()
        return self.handle

    def stop_all(self, reason="stop"):
        self.cleanup_calls += 1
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
        self.commits = []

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
        return self.data.copy()

    def begin_launch_token(self):
        self.token += 1
        self.log.append(("token", self.token))
        return self.token

    def attach_workspace(self, workspace_id, executor, *, display_str="", launch_token=None):
        self.executors.append(executor)
        assert self.attach_gate.wait(4)
        if launch_token != self.token:
            return SimpleNamespace(ok=False, message="启动已取消")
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
            try:
                self.wm.stop_all(reason)
            except RuntimeError as exc:
                return SimpleNamespace(ok=True, data={"cleanup_ok": False, "cleanup_error": str(exc)})
        return SimpleNamespace(ok=True, data={"cleanup_ok": True})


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


def test_cancel_between_authorization_and_attach_never_commits(make_window):
    win, arb, wm, _ = make_window()
    arb.attach_gate.clear()
    win.viewport.start.click()
    wait_for(lambda: bool(arb.executors))
    win.hud.stop.click()
    wait_for(lambda: bool(arb.stops))
    assert win.viewport.parent_xid and win.viewport.blocked
    arb.attach_gate.set()
    wait_for(win.viewport.start.isEnabled)
    assert not arb.commits and arb.data["state"] == "STOPPED"
    assert arb.executors[0].closed and wm.handle is None
    assert not win.viewport.error.isVisible()


def test_attach_rejected_and_legacy_signature(make_window, monkeypatch):
    win, arb, wm, _ = make_window()
    original = arb.attach_workspace
    monkeypatch.setattr(arb, "begin_launch_token", None)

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
        response.data["cleanup_ok"] = len(arb.stops) > 1
        return response

    monkeypatch.setattr(arb, "emergency_stop", cleanup)
    win.close()
    wait_for(lambda: win.released)
    assert wm.handle is None and arb.stops == ["window_closed", "window_closed"]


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
    from PySide6.QtCore import QPoint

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
