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

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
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


class FakeWorkspaceManager:
    def __init__(self, log):
        self.log = log
        self.handle = None
        self.gate = threading.Event()
        self.gate.set()
        self.scans = 0
        self.last_residual_pids = []

    def start_workspace(self, app_preset=None, app_url=None, *, parent_xid=None):
        assert threading.current_thread() is not threading.main_thread()
        self.log.append(("launch", app_preset, app_url, parent_xid))
        assert self.gate.wait(4)
        self.handle = SimpleNamespace(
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
        return self.handle

    def stop_all(self, reason="stop"):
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

    def attach_workspace(self, workspace_id, executor, *, display_str=""):
        self.executors.append(executor)
        assert self.attach_gate.wait(4)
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
        self.log.append("handback")
        if self.reject_handback:
            return SimpleNamespace(ok=False, message="交还失败")
        self.data.update(state="AGENT_RUNNING", generation=self.data["generation"] + 1, must_observe=True)
        return SimpleNamespace(ok=True)

    def emergency_stop(self, reason="ui_stop"):
        assert threading.current_thread() is not threading.main_thread()
        self.stops.append(reason)
        if self.data["state"] != "STOPPED":
            self.data.update(state="STOPPED", generation=self.data["generation"] + 1, stop_reason=reason)
            if self.executors:
                self.executors[-1].close()
            self.wm.stop_all(reason)
        return SimpleNamespace(ok=True)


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

    def register_window(self, xid):
        self.log.append(("grab", xid))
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
        ("STOPPED", "工作区已停止", "#71717A", {"start", "apps"}),
        ("IDLE", "工作区就绪 · 等待智能体观察", "#38BDF8", {"takeover", "stop"}),
        ("AGENT_RUNNING", "智能体正在操作工作区 · 按 Esc 急停", "#339CFF", {"takeover", "stop"}),
        ("HANDOFF_PENDING", "正在交接，等待在途动作收尾…", "#F59E0B", {"stop"}),
        ("HUMAN_CONTROL", "你已接管控制权 · 可直接操作", "#22C55E", {"handback", "stop"}),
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
        key for key in ("start", "apps", "takeover", "handback", "stop") if getattr(win.hud, key).isVisible()
    } == actions
    assert win.hud.pin.isVisible() and win.hud.drawer.isVisible()


def test_one_click_and_release_barrier(make_window):
    win, arb, wm, log = make_window()
    assert win.viewport.start.isVisible()
    win.viewport.apps.options["firefox"].click()
    assert win.hud.apps.selected == "firefox"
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
    assert win.hud.toast.text() == "交还失败"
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
    wait_for(lambda: "已拦截" in win.hud.toast.text())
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
    assert "门禁创建失败" in win.hud.toast.text() and win.viewport.start.isVisible()


def test_drawer_does_not_resize_native_surface(make_window):
    win, arb, wm, log = make_window()
    win.resize(680, 550)
    launch(win)
    size = win.viewport.surface.size()
    assert win.drawer.isHidden()
    arb.data["latest_view_id"] = "long" * 200
    win.controller.publish()
    win.hud.drawer.click()
    wait_for(lambda: win.drawer.width() == DRAWER_WIDTH)
    wait_for(lambda: "PGID 13" in win.drawer.processes.toPlainText())
    assert win.width() > 680
    field = win.drawer.values["latest_view_id"]
    assert field.toPlainText() == arb.data["latest_view_id"]
    assert field.document().size().height() > 100 and field.verticalScrollBar().maximum() == 0
    assert win.drawer.values["MCP URL"].toPlainText().endswith("path" * 60)
    assert win.viewport.surface.size() == size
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
    wait_for(lambda: win.hud.toast.isVisible())
    assert "已拦截旧代次动作" in win.hud.toast.text()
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
