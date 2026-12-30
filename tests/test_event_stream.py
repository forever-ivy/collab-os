"""UI 游标、动作遥测与交接并发回归，无需 Qt 或 X11。"""

from __future__ import annotations

import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from itertools import pairwise
from unittest.mock import Mock

import pytest

from collab_os.arbiter import ControlArbiter
from collab_os.executor import DisplayUnavailableError, FakeExecutor, GuardedX11Executor
from collab_os.models import ControlState, ErrorCode, UiEventBatch


def _ready(**kwargs):
    arbiter = ControlArbiter(**kwargs)
    executor = FakeExecutor(64, 48)
    assert arbiter.attach_workspace("ws-1", executor).ok
    return arbiter, executor


def _view(arbiter):
    resp, obs = arbiter.observe("before_action")
    assert resp.ok and obs is not None
    return obs


def test_independent_cursors_replay_limits_immutability_and_unsubscribe():
    arbiter, _ = _ready()
    first = arbiter.subscribe_events(replay=100)
    second = arbiter.subscribe_events()
    assert arbiter.drain_events(second) == UiEventBatch(())
    _view(arbiter)
    assert arbiter.drain_events(first, limit=0) == UiEventBatch(())
    batch = arbiter.drain_events(first, limit=1)
    assert isinstance(batch.events, tuple)
    assert batch.events[0].event == "workspace_attached"
    with pytest.raises(FrozenInstanceError):
        batch.events[0].seq = 100
    with pytest.raises(FrozenInstanceError):
        batch.dropped = 1
    assert arbiter.drain_events(first) == arbiter.drain_events(second)
    arbiter.unsubscribe_events(first)
    arbiter.unsubscribe_events(first)
    _view(arbiter)
    assert arbiter.drain_events(first) == UiEventBatch(())
    assert [e.seq for e in arbiter.drain_events(second).events] == [3]
    assert [e.seq for e in arbiter.drain_events(arbiter.subscribe_events(replay=2)).events] == [2, 3]


def test_overflow_counts_only_unread_events_for_each_subscriber():
    arbiter = ControlArbiter()
    slow = arbiter.subscribe_events()
    fast = arbiter.subscribe_events()
    for _ in range(10):
        arbiter.observe()
    assert len(arbiter.drain_events(fast).events) == 10
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(arbiter.observe, ["offline"] * 1020))
    batch = arbiter.drain_events(slow)
    assert batch.dropped == 6
    assert [e.seq for e in batch.events] == list(range(7, 135))
    assert arbiter.drain_events(slow, limit=1).dropped == 0
    remainder = arbiter.drain_events(fast, limit=2000)
    assert remainder.dropped == 0
    assert [e.seq for e in remainder.events] == list(range(11, 1031))
    assert arbiter.drain_events(fast) == UiEventBatch(())


@pytest.mark.parametrize("text", ["周五上午", "中" * 16, "🎯" * 16 + "私密后缀"])
def test_telemetry_pairs_match_original_view_and_keep_full_text_only_in_audit(text):
    arbiter, _ = _ready()
    sub = arbiter.subscribe_events(replay=1)
    responses = []
    for operation, args in [
        (arbiter.click, (20, 31)),
        (arbiter.type_text, (text,)),
        (arbiter.press, ("enter",)),
    ]:
        view = _view(arbiter)
        responses.append(operation(view.view_id, *args, generation=view.generation))
    events = arbiter.drain_events(sub).events
    assert [(e.action, e.phase) for e in events[:2]] == [("workspace", "ready"), ("observe", "done")]
    assert [e.seq for e in events] == list(range(1, 11))
    assert all(a.monotonic_ts <= b.monotonic_ts for a, b in pairwise(events))
    for i, action in enumerate(("click", "type_text", "press")):
        obs, auth, done = events[1 + i * 3 : 4 + i * 3]
        assert [e.event for e in (obs, auth, done)] == ["observe_ok", f"{action}_authorized", f"{action}_done"]
        assert obs.view_id == auth.view_id == done.view_id
        assert auth.op_id == done.op_id == responses[i].data["op_id"]
        assert auth.request_generation == done.request_generation == obs.generation
        assert auth.action_generation == done.action_generation == obs.generation
        for event in (obs, auth, done):
            assert event.workspace_id == "ws-1" and event.state == "AGENT_RUNNING" and event.code == "OK"
            assert (event.width, event.height) == (64, 48)
            assert not hasattr(event, "png_bytes")
    assert [(e.x, e.y) for e in events[2:4]] == [(20, 31)] * 2
    assert events[5].text_length == events[6].text_length == len(text)
    assert events[5].text_preview == ""
    assert events[6].text_preview == (text if len(text) <= 16 else text[:15] + "…")
    assert events[8].key == events[9].key == "Return"
    assert arbiter.recent_events()[6].actual_text == text


def test_rejections_failures_and_no_input_or_command_in_ui(monkeypatch):
    arbiter, executor = _ready()
    view = _view(arbiter)
    sub = arbiter.subscribe_events()
    private = "敏感内容"
    arbiter.type_text(view.view_id, private + "\n", generation=1)
    arbiter.type_text(view.view_id, private, generation=0)
    arbiter.press(view.view_id, private, generation=1)
    arbiter.click(view.view_id, 64, 0, generation=1)

    def fail(text):
        raise RuntimeError(f"/usr/bin/xdotool type {text}")

    monkeypatch.setattr(executor, "run_type_text", fail)
    assert arbiter.type_text(view.view_id, private).code == ErrorCode.INTERNAL_ERROR
    executor.fail_display = True
    assert arbiter.observe()[0].code == ErrorCode.DISPLAY_UNAVAILABLE
    events = arbiter.drain_events(sub).events
    assert [e.request_generation for e in events[:4]] == [1, 0, 1, 1]
    assert [(e.event, e.code) for e in events] == [
        ("type_text_rejected", "TEXT_TOO_LONG"),
        ("type_text_rejected", "STALE_GENERATION"),
        ("press_rejected", "INVALID_INPUT"),
        ("click_rejected", "INVALID_INPUT"),
        ("type_text_authorized", "OK"),
        ("type_text_failed", "INTERNAL_ERROR"),
        ("observe_failed", "DISPLAY_UNAVAILABLE"),
    ]
    assert events[4].op_id == events[5].op_id
    assert events[5].message and events[6].message
    assert private not in repr(events) and "xdotool" not in repr(events)
    assert all(e.text_preview == "" for e in events)


def test_takeover_discards_old_capture_and_drains_before_handback_and_stop(monkeypatch):
    arbiter, executor = _ready()
    sub = arbiter.subscribe_events()
    original = arbiter._emit_event

    def unlocked(**kwargs):
        assert not arbiter._cond._is_owned()
        original(**kwargs)

    monkeypatch.setattr(arbiter, "_emit_event", unlocked)
    executor.on_capture_enter = threading.Event()
    executor.capture_gate = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(arbiter.observe)
        try:
            assert executor.on_capture_enter.wait(2)
            assert arbiter.request_takeover("user").ok
            assert arbiter.observe()[0].code == ErrorCode.HUMAN_IN_CONTROL
            assert arbiter.press("old", "Tab").code == ErrorCode.HUMAN_IN_CONTROL
        finally:
            executor.capture_gate.set()
        assert future.result(2)[1] is None
    assert arbiter.handback().ok
    arbiter.emergency_stop("end")
    assert arbiter.observe()[0].code == ErrorCode.STOPPED
    events = arbiter.drain_events(sub).events
    assert [(e.event, e.phase, e.generation) for e in events] == [
        ("takeover_pending", "pending", 1),
        ("takeover_pending_drained", "drained", 1),
        ("takeover_ready", "ready", 2),
        ("observe_rejected", "rejected", 2),
        ("press_rejected", "rejected", 2),
        ("observe_discarded", "discarded", 2),
        ("handback", "done", 3),
        ("stop_requested", "pending", 4),
        ("emergency_stop", "done", 4),
        ("observe_rejected", "rejected", 4),
    ]
    assert events[5].action_generation == 1 and events[5].width == 64
    assert events[0].reason == "user" and events[7].reason == "end"
    assert [e.event for e in arbiter.recent_events()[1:]] == [
        e.event for e in events if e.event not in ("takeover_pending", "stop_requested")
    ]


def test_capture_failure_does_not_publish_exception_paths(monkeypatch):
    arbiter, executor = _ready()
    sub = arbiter.subscribe_events()

    def fail():
        raise OSError("unable to capture: /private/Xauthority")

    monkeypatch.setattr(executor, "capture", fail)
    resp, obs = arbiter.observe()
    assert not resp.ok and obs is None
    (event,) = arbiter.drain_events(sub).events
    assert event.event == "observe_failed" and event.code == "INTERNAL_ERROR"
    assert event.message and "Xauthority" not in repr(event)


def test_blocked_audit_does_not_block_snapshot_subscription_or_stop(monkeypatch):
    arbiter, _ = _ready()
    view = _view(arbiter)
    sub = arbiter.subscribe_events()
    blocked = threading.Event()
    resume = threading.Event()
    original = arbiter._emit_event

    def slow_audit(**kwargs):
        if kwargs["event"] == "click_rejected":
            blocked.set()
            assert resume.wait(3)
        original(**kwargs)

    monkeypatch.setattr(arbiter, "_emit_event", slow_audit)
    with ThreadPoolExecutor(2) as pool:
        rejected = pool.submit(arbiter.click, view.view_id, 1, 2, generation=0)
        try:
            assert blocked.wait(2)
            assert pool.submit(arbiter.snapshot).result(1)["state"] == "AGENT_RUNNING"
            assert pool.submit(arbiter.emergency_stop).result(1).ok
            assert [e.event for e in arbiter.drain_events(sub).events] == [
                "click_rejected",
                "stop_requested",
                "emergency_stop",
            ]
        finally:
            resume.set()
        assert rejected.result(2).code == ErrorCode.STALE_GENERATION


@pytest.mark.parametrize("follower", [False, True])
def test_takeover_timeout_cleanup_runs_without_outer_lock(follower, monkeypatch):
    cleaning = threading.Event()
    finish = threading.Event()
    calls = []

    def cleanup(reason):
        calls.append(reason)
        cleaning.set()
        assert finish.wait(3)
        return {"residual_pids": []}

    arbiter, executor = _ready(handoff_timeout_sec=0.08, on_emergency_stop=cleanup)
    view = _view(arbiter)
    sub = arbiter.subscribe_events()
    entered = threading.Event()
    unblock = threading.Event()

    # 让发起者卡在锁外释键，使后续接管请求走第二条超时路径。
    if follower:

        def release():
            if not entered.is_set():
                entered.set()
                assert unblock.wait(3)

        monkeypatch.setattr(executor, "release_all_keys", release)
    else:
        executor.on_action_enter = entered
        executor.action_gate = unblock

    with ThreadPoolExecutor(3) as pool:
        first = (
            pool.submit(arbiter.request_takeover) if follower else pool.submit(arbiter.click, view.view_id, 2, 3)
        )
        try:
            assert entered.wait(2)
            takeover = pool.submit(arbiter.request_takeover)
            assert cleaning.wait(2)
            assert pool.submit(arbiter.snapshot).result(1)["state"] == "STOPPED"
            pending = arbiter.drain_events(sub).events
            assert pending[-1].event == "stop_requested"
            assert pending[-1].reason == "handoff_timeout"
            assert sum(e.event == "takeover_pending" for e in pending) == 1
            finish.set()
            result = takeover.result(2)
            assert not result.ok and result.code == ErrorCode.HANDOFF_TIMEOUT
            assert result.data["residual_pids"] == []
            assert arbiter.drain_events(sub).events[0].event == "emergency_stop"
        finally:
            finish.set()
            unblock.set()
        if follower:
            assert first.result(2).code == ErrorCode.HANDOFF_TIMEOUT
        else:
            assert first.result(2).code == ErrorCode.DISPLAY_UNAVAILABLE
        assert calls == ["handoff_timeout"]


def test_late_writer_keeps_original_metadata_and_cannot_change_new_slot():
    arbiter, old = _ready()
    view = _view(arbiter)
    sub = arbiter.subscribe_events()
    new = FakeExecutor(32, 24)
    for executor in (old, new):
        executor.on_action_enter = threading.Event()
        executor.action_gate = threading.Event()
    with ThreadPoolExecutor(2) as pool:
        late = pool.submit(arbiter.click, view.view_id, 3, 4)
        try:
            assert old.on_action_enter.wait(2)
            arbiter.emergency_stop()
            assert arbiter.attach_workspace("ws-2", new).ok
            next_view = _view(arbiter)
            current = pool.submit(arbiter.press, next_view.view_id, "Tab")
            assert new.on_action_enter.wait(2)
            before = arbiter.snapshot()
            assert before["inflight_op_id"]
            old.action_gate.set()
            assert late.result(2).code == ErrorCode.DISPLAY_UNAVAILABLE
            assert arbiter.snapshot() == before
            events = arbiter.drain_events(sub).events
            assert [e.seq for e in events] == list(range(3, 3 + len(events)))
            assert events[-1].workspace_id == "ws-1" and events[-1].op_id == events[0].op_id
            assert events[-1].action_generation == view.generation
            assert events[-1].generation == next_view.generation
            assert events[-1].width == 64 and events[-2].width == 32
        finally:
            old.action_gate.set()
            new.action_gate.set()
        assert current.result(2).ok
        assert arbiter.snapshot()["inflight_op_id"] is None


def test_authorization_audit_failure_cannot_strand_the_inflight_slot(monkeypatch):
    arbiter, executor = _ready()
    view = _view(arbiter)
    sub = arbiter.subscribe_events()
    original = arbiter._emit_event

    def audit(**kwargs):
        if kwargs["event"] == "click_authorized":
            raise OSError("audit unavailable")
        original(**kwargs)

    monkeypatch.setattr(arbiter, "_emit_event", audit)
    assert arbiter.click(view.view_id, 1, 1).code == ErrorCode.INTERNAL_ERROR
    assert executor.ops == []
    assert arbiter.snapshot()["inflight_op_id"] is None
    assert arbiter.snapshot()["must_observe"]
    assert [e.event for e in arbiter.drain_events(sub).events] == ["click_authorized", "click_failed"]
    assert arbiter.request_takeover().ok


def test_inflight_done_precedes_drained_and_keeps_its_own_geometry():
    arbiter, executor = _ready()
    view = _view(arbiter)
    sub = arbiter.subscribe_events()
    executor.on_action_enter = threading.Event()
    executor.action_gate = threading.Event()
    with ThreadPoolExecutor(2) as pool:
        action = pool.submit(arbiter.click, view.view_id, 5, 6)
        try:
            assert executor.on_action_enter.wait(2)
            executor.width, executor.height = 80, 50
            _view(arbiter)
            takeover = pool.submit(arbiter.request_takeover)
            with arbiter._cond:
                assert arbiter._cond.wait_for(lambda: arbiter.snapshot()["state"] == "HANDOFF_PENDING", timeout=2)
            events = arbiter.drain_events(sub).events
            assert [e.event for e in events] == ["click_authorized", "observe_ok", "takeover_pending"]
            assert events[1].width == 80
        finally:
            executor.action_gate.set()
        assert action.result(2).ok and takeover.result(2).ok
    done, drained, ready = arbiter.drain_events(sub).events
    assert done.event == "click_done" and done.state == "HANDOFF_PENDING"
    assert done.op_id == events[0].op_id and (done.width, done.height) == (64, 48)
    assert drained.event == "takeover_pending_drained" and ready.event == "takeover_ready"


def test_x11_releases_entire_bitmap_modifiers_and_buttons_and_verifies(monkeypatch, tmp_path):
    from Xlib import X
    from Xlib.ext import xtest

    executor = GuardedX11Executor(":99", str(tmp_path))
    display = executor._dpy = Mock()
    display.keysym_to_keycode.return_value = 50
    pressed = bytearray(32)
    for code in (0, 7, 8, 37, 38, 71, 121, 204, 255):
        pressed[code // 8] |= 1 << (code % 8)
    display.query_keymap.side_effect = [pressed, bytes(32)]
    events = []
    monkeypatch.setattr(xtest, "fake_input", lambda dpy, kind, detail: events.append((kind, detail)))
    executor.release_all_keys()
    assert events == [(X.KeyRelease, k) for k in (8, 37, 38, 50, 71, 121, 204, 255)] + [
        (X.ButtonRelease, b) for b in (1, 2, 3)
    ]
    assert [c[0] for c in display.method_calls if c[0] != "keysym_to_keycode"] == [
        "query_keymap", "sync", "query_keymap"
    ]
    display.query_keymap.side_effect = [pressed, pressed]
    with pytest.raises(DisplayUnavailableError, match="38"):
        executor.release_all_keys()


def test_guarded_release_and_close_locks_are_bounded_and_close_interrupts_socket(tmp_path):
    executor = GuardedX11Executor(":99", str(tmp_path))
    display = executor._dpy = Mock()
    client, server = socket.socketpair()
    with client, server, executor._io_lock:
        display.display.socket = client
        server.settimeout(0.5)
        with pytest.raises(TimeoutError):
            executor.release_all_keys(timeout_sec=0.01)
        with pytest.raises(TimeoutError):
            executor.close(timeout_sec=0.01)
        assert server.recv(1) == b""
    executor.close()
    display.close.assert_called_once()
    with pytest.raises(DisplayUnavailableError):
        executor.release_all_keys()


def test_x11_blocked_query_times_out_while_holding_lock_then_close_wakes_it(tmp_path):
    executor = GuardedX11Executor(":99", str(tmp_path))
    display = executor._dpy = Mock()
    interrupted = threading.Event()

    def query():
        interrupted.wait(2)
        raise OSError("disconnected")

    display.query_keymap.side_effect = query
    display.display.socket.shutdown.side_effect = lambda how: interrupted.set()
    try:
        with pytest.raises(TimeoutError):
            executor.release_all_keys(timeout_sec=0.1)
        assert executor._io_lock.locked()
        executor.close(timeout_sec=0.5)
        assert interrupted.is_set() and not executor._io_lock.locked()
        display.display.socket.shutdown.assert_called_once_with(socket.SHUT_RDWR)
    finally:
        interrupted.set()


@pytest.mark.parametrize("replace_workspace", [False, True])
def test_handback_releases_outside_lock_then_rechecks_generation(monkeypatch, replace_workspace):
    arbiter, executor = _ready()
    view = _view(arbiter)
    human = arbiter.request_takeover()
    entered, unblock = threading.Event(), threading.Event()

    def release():
        if not entered.is_set():
            entered.set()
            assert unblock.wait(2)

    monkeypatch.setattr(executor, "release_all_keys", release)
    with ThreadPoolExecutor(1) as pool:
        returning = pool.submit(arbiter.handback)
        try:
            assert entered.wait(1)
            assert arbiter.snapshot()["state"] == "HUMAN_CONTROL"
            assert arbiter.observe()[0].code == ErrorCode.HUMAN_IN_CONTROL
            assert arbiter.click(view.view_id, 3, 4).code == ErrorCode.HUMAN_IN_CONTROL
            assert arbiter.handback().code == ErrorCode.BUSY
            if replace_workspace:
                arbiter.emergency_stop()
                assert arbiter.attach_workspace("ws-2", FakeExecutor()).ok
                assert arbiter.request_takeover().ok
                before = arbiter.snapshot()
        finally:
            unblock.set()
        result = returning.result(1)
    if replace_workspace:
        assert not result.ok and arbiter.snapshot() == before
    else:
        assert result.ok and result.generation == human.generation + 1
        assert arbiter.snapshot()["latest_view_id"] is None and arbiter.snapshot()["must_observe"]
        assert _view(arbiter).generation == result.generation


@pytest.mark.parametrize("handback", [False, True])
@pytest.mark.parametrize("failure", [DisplayUnavailableError, RuntimeError, TimeoutError])
def test_release_failure_keeps_gate_closed_and_wakes_waiters(handback, failure, monkeypatch):
    arbiter, executor = _ready()
    if handback:
        assert arbiter.request_takeover().ok
    monkeypatch.setattr(executor, "release_all_keys", Mock(side_effect=failure("failed")))
    response = arbiter.handback() if handback else arbiter.request_takeover()
    assert not response.ok and response.state == ControlState.STOPPED
    assert response.code == {
        DisplayUnavailableError: ErrorCode.DISPLAY_UNAVAILABLE,
        RuntimeError: ErrorCode.INTERNAL_ERROR,
        TimeoutError: ErrorCode.HANDOFF_TIMEOUT,
    }[failure]
    assert arbiter.observe()[0].code == ErrorCode.STOPPED
    assert executor.closed
    assert arbiter.snapshot()["cleanup_ok"] and arbiter.snapshot()["cleanup_error"] == ""


@pytest.mark.parametrize("handback", [False, True])
def test_blocked_legacy_release_obeys_handoff_deadline_and_kills_before_close(handback, monkeypatch):
    resume = threading.Event()
    order = []

    def cleanup(reason, *, force_xephyr=False):
        order.append((reason, force_xephyr))
        resume.set()

    arbiter, executor = _ready(handoff_timeout_sec=0.08, on_emergency_stop=cleanup)
    if handback:
        assert arbiter.request_takeover().ok

    def release():
        order.append("release")
        assert resume.wait(2)

    monkeypatch.setattr(executor, "release_all_keys", release)
    monkeypatch.setattr(executor, "close", lambda: order.append("close"))
    start = time.monotonic()
    try:
        response = arbiter.handback() if handback else arbiter.request_takeover()
        assert time.monotonic() - start < 0.75
        assert response.code == ErrorCode.HANDOFF_TIMEOUT and response.state == ControlState.STOPPED
        assert order == ["release", ("handoff_timeout", True), "close"]
    finally:
        resume.set()


def test_takeover_passes_only_remaining_inflight_budget_to_release(monkeypatch):
    arbiter, executor = _ready(handoff_timeout_sec=1.0)
    view = _view(arbiter)
    executor.on_action_enter, executor.action_gate = threading.Event(), threading.Event()
    budgets = []

    def release(*, timeout_sec):
        budgets.append(timeout_sec)

    monkeypatch.setattr(executor, "release_all_keys", release)
    with ThreadPoolExecutor(2) as pool:
        action = pool.submit(arbiter.click, view.view_id, 1, 1)
        try:
            assert executor.on_action_enter.wait(1)
            takeover = pool.submit(arbiter.request_takeover)
            with arbiter._cond:
                assert arbiter._cond.wait_for(lambda: arbiter.snapshot()["state"] == "HANDOFF_PENDING", 1)
            time.sleep(0.06)
        finally:
            executor.action_gate.set()
        assert action.result(1).ok and takeover.result(1).ok
    assert len(budgets) == 2 and 0 < budgets[-1] < 0.96


def test_launch_cancellation_and_supersession_are_atomic_even_when_already_stopped():
    arbiter = ControlArbiter()
    token = arbiter.begin_launch_token()
    entered, proceed = threading.Event(), threading.Event()

    def launch():
        entered.set()
        assert proceed.wait(2)
        return arbiter.attach_workspace("cancelled", FakeExecutor(), launch_token=token)

    with ThreadPoolExecutor(1) as pool:
        late = pool.submit(launch)
        try:
            assert entered.wait(1)
            assert arbiter.emergency_stop().data["cleanup_ok"] is True
        finally:
            proceed.set()
        result = late.result(1)
    assert not result.ok and result.code == ErrorCode.STOPPED
    assert arbiter.observe()[0].code == arbiter.click("late", 1, 1).code == ErrorCode.STOPPED
    old, current = arbiter.begin_launch_token(), arbiter.begin_launch_token()
    assert current > old > token
    assert arbiter.attach_workspace("old", FakeExecutor(), launch_token=old).code == ErrorCode.STOPPED
    assert arbiter.attach_workspace("new", FakeExecutor(), launch_token=current).ok
    assert arbiter.attach_workspace("duplicate", FakeExecutor(), launch_token=current).code == ErrorCode.STOPPED
    before = arbiter.snapshot()
    arbiter.emergency_stop("xephyr_exited", workspace_id="old")
    assert arbiter.snapshot() == before
    assert arbiter.emergency_stop("xephyr_exited", workspace_id="new").state == ControlState.STOPPED
    assert arbiter.attach_workspace("replay", FakeExecutor(), launch_token=current).code == ErrorCode.STOPPED
    assert arbiter.attach_workspace("legacy", FakeExecutor()).ok


def test_audit_disk_failure_keeps_memory_events_and_never_strands_handoff(tmp_path, caplog):
    path = tmp_path / "events.jsonl"
    arbiter, _ = _ready(log_path=str(path))
    path.unlink()
    path.mkdir()
    assert arbiter.request_takeover().ok
    assert arbiter.handback().ok
    assert arbiter.emergency_stop().data["cleanup_ok"] is True
    assert "审计日志写入失败" in caplog.text
    assert [e.event for e in arbiter.recent_events()][-4:] == [
        "takeover_pending_drained", "takeover_ready", "handback", "emergency_stop"
    ]


@pytest.mark.parametrize("result", [None, {"residual_pids": [11, 22]}, OSError("kill failed"), {"cleanup_error": "bad"}])
def test_cleanup_status_persists_for_repeated_emergency_stop(result):
    def cleanup(reason):
        if isinstance(result, Exception):
            raise result
        return result

    arbiter, _ = _ready(on_emergency_stop=cleanup)
    first = arbiter.emergency_stop()
    assert first.data["stop_reason"] == "emergency_stop"
    assert first.data["cleanup_ok"] is (result is None)
    assert first.data["residual_pids"] == (result.get("residual_pids", []) if isinstance(result, dict) else [])
    if result is not None:
        assert first.data["cleanup_error"]
    assert arbiter.emergency_stop().data == first.data


@pytest.mark.parametrize("stuck", ["release_all_keys", "close"])
def test_stop_timeout_forces_cleanup_and_retries_close_without_hanging(stuck, monkeypatch):
    resume = threading.Event()
    calls = []

    def cleanup(reason, *, force_xephyr=False):
        calls.append((reason, force_xephyr))
        resume.set()

    arbiter, executor = _ready(on_emergency_stop=cleanup)
    blocked = Mock(side_effect=lambda: resume.wait(3))
    monkeypatch.setattr(executor, stuck, blocked)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(arbiter.emergency_stop, "stop_now")
        try:
            response = future.result(1.5)
        finally:
            resume.set()
    assert calls == [("stop_now", True)]
    assert response.data["cleanup_ok"] is True and response.data["cleanup_error"] == ""
    assert arbiter.snapshot()["cleanup_ok"] and arbiter.snapshot()["cleanup_error"] == ""
    assert "release_warning" in arbiter.recent_events()[-1].detail
    assert arbiter.attach_workspace("restarted", FakeExecutor(), launch_token=arbiter.begin_launch_token()).ok
    assert blocked.call_count == (2 if stuck == "close" else 1)


@pytest.mark.parametrize("explicit", [False, True])
def test_cancel_launch_token_fences_waiting_attach_without_io(explicit):
    cleanup = Mock()
    arbiter = ControlArbiter(on_emergency_stop=cleanup)
    token = arbiter.begin_launch_token()
    assert arbiter.bind_launch_workspace(token, "late")
    barrier = threading.Barrier(2)
    proceed = threading.Event()

    def attach():
        barrier.wait(timeout=2)
        assert proceed.wait(2)
        return arbiter.attach_workspace("late", FakeExecutor(), launch_token=token)

    with ThreadPoolExecutor(2) as pool:
        result = pool.submit(attach)
        barrier.wait(timeout=2)
        try:
            with arbiter._log_lock:
                pool.submit(arbiter.cancel_launch_token, token if explicit else None).result(0.5)
        finally:
            proceed.set()
        assert result.result(1).code == ErrorCode.STOPPED
    assert not arbiter.bind_launch_workspace(token, "late")
    cleanup.assert_not_called()
    assert not arbiter.recent_events()


@pytest.mark.parametrize("bound", [False, True])
def test_late_watchdog_and_cancellation_do_not_revoke_new_launch(bound):
    arbiter = ControlArbiter()
    old = arbiter.begin_launch_token()
    assert arbiter.bind_launch_workspace(old, "old")
    token = arbiter.begin_launch_token()
    assert not arbiter.bind_launch_workspace(old, "old")
    if bound:
        assert arbiter.bind_launch_workspace(token, "new")
    arbiter.cancel_launch_token(old)
    arbiter.emergency_stop("xephyr_exited", workspace_id="old")
    assert arbiter.bind_launch_workspace(token, "new")
    assert not arbiter.bind_launch_workspace(token, "old")
    assert not arbiter.attach_workspace("old", FakeExecutor(), launch_token=token).ok
    assert arbiter.attach_workspace("new", FakeExecutor(), launch_token=token).ok
    assert not arbiter.bind_launch_workspace(token, "new")
    assert arbiter.emergency_stop("xephyr_exited", workspace_id="old").code == ErrorCode.STALE_GENERATION
    assert arbiter.observe()[0].ok


@pytest.mark.parametrize("failure", [(False, "引擎不匹配"), RuntimeError("IBus 断开"), TimeoutError()])
def test_handback_reset_failure_keeps_human_control_and_can_retry(failure):
    reset = Mock(side_effect=[failure, (True, "")])
    arbiter, executor = _ready(on_handback_reset_ime=reset)
    view = _view(arbiter)
    human = arbiter.request_takeover()
    reset.assert_not_called()
    sub = arbiter.subscribe_events()
    result = arbiter.handback()
    assert not result.ok and result.code == ErrorCode.INTERNAL_ERROR
    assert result.state == ControlState.HUMAN_CONTROL and result.generation == human.generation
    assert arbiter.drain_events(sub).events[0].event == "handback_failed"
    assert arbiter.observe()[0].code == ErrorCode.HUMAN_IN_CONTROL
    assert arbiter.type_text(view.view_id, "未授权").code == ErrorCode.HUMAN_IN_CONTROL
    assert not executor.ops and not executor.closed
    assert arbiter.handback().ok and arbiter.snapshot()["must_observe"]
    assert _view(arbiter).generation == human.generation + 1


def test_handback_reset_runs_after_release_outside_lock_and_discards_late_success(monkeypatch):
    arbiter, executor = _ready(handoff_timeout_sec=1)
    assert arbiter.request_takeover().ok
    entered, proceed = threading.Event(), threading.Event()
    order = []

    def release(*, timeout_sec):
        order.append(("release", timeout_sec))

    def reset(timeout):
        order.append(("reset", timeout))
        entered.set()
        assert proceed.wait(2)
        return True, ""

    monkeypatch.setattr(executor, "release_all_keys", release)
    arbiter.set_handback_reset_ime_callback(reset)
    with ThreadPoolExecutor(1) as pool:
        returning = pool.submit(arbiter.handback)
        try:
            assert entered.wait(1)
            assert [step for step, _ in order] == ["release", "reset"]
            assert 0 < order[1][1] < order[0][1] <= 1
            assert arbiter.snapshot()["state"] == "HUMAN_CONTROL"
            assert arbiter.handback().code == ErrorCode.BUSY
            assert arbiter.observe()[0].code == ErrorCode.HUMAN_IN_CONTROL
            arbiter.emergency_stop()
            assert arbiter.attach_workspace("replacement", FakeExecutor()).ok
            assert arbiter.request_takeover().ok
            before = arbiter.snapshot()
        finally:
            proceed.set()
        assert not returning.result(1).ok and arbiter.snapshot() == before


def test_handback_hung_reset_obeys_deadline_without_stopping_workspace():
    resume = threading.Event()

    def reset(_timeout):
        resume.wait(2)
        return True, ""

    arbiter, executor = _ready(handoff_timeout_sec=0.1, on_handback_reset_ime=reset)
    assert arbiter.request_takeover().ok
    start = time.monotonic()
    try:
        result = arbiter.handback()
        assert time.monotonic() - start < 0.75
        assert result.code == ErrorCode.INTERNAL_ERROR and result.state == ControlState.HUMAN_CONTROL
        assert not executor.closed
    finally:
        resume.set()


def test_retry_cleanup_retries_final_close_and_preserves_original_stop_reason(monkeypatch):
    cleanup = Mock(return_value={"residual_pids": []})
    arbiter, executor = _ready(on_emergency_stop=cleanup)
    assert arbiter.retry_cleanup().code == ErrorCode.INVALID_STATE
    close = Mock(side_effect=[TimeoutError(), OSError("still open"), None])
    monkeypatch.setattr(executor, "close", close)
    stop = arbiter.emergency_stop("manual")
    assert not stop.data["cleanup_ok"] and "still open" in arbiter.snapshot()["cleanup_error"]
    assert not arbiter.attach_workspace("too early", FakeExecutor()).ok
    assert not arbiter.bind_launch_workspace(arbiter.begin_launch_token(), "too early")
    assert close.call_count == 2
    sub = arbiter.subscribe_events()
    result = arbiter.retry_cleanup()
    assert result.ok and result.data["stop_reason"] == "manual"
    assert result.data["cleanup_ok"] and result.data["cleanup_error"] == ""
    assert arbiter.emergency_stop().data == result.data and close.call_count == 3
    cleanup.assert_called_with("retry_cleanup")
    (event,) = arbiter.drain_events(sub).events
    assert event.event == "retry_cleanup" and event.phase == "done"
    assert arbiter.attach_workspace("new", FakeExecutor()).ok


def test_retry_cleanup_deadline_concurrency_and_failure_snapshot():
    entered, resume = threading.Event(), threading.Event()

    def cleanup(reason, *, timeout_sec):
        if reason == "retry_cleanup":
            assert 0 < timeout_sec <= 0.2
            entered.set()
            assert resume.wait(2)
        return {"residual_pids": [42]}

    arbiter, _ = _ready(on_emergency_stop=cleanup)
    arbiter.emergency_stop("xephyr_exited", workspace_id="ws-1")
    assert not arbiter.snapshot()["cleanup_ok"] and "42" in arbiter.snapshot()["cleanup_error"]
    sub = arbiter.subscribe_events()
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(arbiter.retry_cleanup, timeout_sec=0.2)
        try:
            assert entered.wait(1)
            assert not arbiter.snapshot()["cleanup_ok"]
            assert arbiter.retry_cleanup().code == ErrorCode.BUSY
            assert not arbiter.attach_workspace("too early", FakeExecutor()).ok
            response = result.result(0.8)
            assert not response.ok and response.code == ErrorCode.INTERNAL_ERROR
            assert "超时" in arbiter.snapshot()["cleanup_error"]
            assert arbiter.drain_events(sub).events[-1].phase == "failed"
            assert not arbiter.retry_cleanup().ok
        finally:
            resume.set()


def test_bounded_call_reuses_steady_state_worker_without_spawning_per_call(monkeypatch):
    from collab_os import executor as ex_mod

    with ex_mod._WORKER_POOL_LOCK:
        stale = list(ex_mod._IDLE_WORKERS)
        ex_mod._IDLE_WORKERS.clear()
    for worker in stale:
        worker.retire()

    orig_thread = threading.Thread
    spawns = 0

    def counting_thread(*args, **kwargs):
        nonlocal spawns
        spawns += 1
        return orig_thread(*args, **kwargs)

    monkeypatch.setattr(threading, "Thread", counting_thread)
    for i in range(500):
        assert ex_mod._bounded_call(lambda v=i: v, 1.0) == i
    assert spawns == 1


def test_bounded_call_timeout_retires_hung_worker_without_blocking_followup(monkeypatch, tmp_path):
    from Xlib.ext import xtest
    from collab_os.executor import _bounded_call

    started = threading.Event()
    release_hung = threading.Event()
    hung_thread_id: list[int] = []

    def hung_op():
        hung_thread_id.append(threading.get_ident())
        started.set()
        release_hung.wait(2.0)

    executor = GuardedX11Executor(":99", str(tmp_path))
    display = executor._dpy = Mock()
    display.keysym_to_keycode.return_value = 50
    display.query_keymap.return_value = bytes(32)
    monkeypatch.setattr(xtest, "fake_input", lambda *args, **kwargs: None)

    try:
        t0 = time.monotonic()
        with pytest.raises(TimeoutError):
            _bounded_call(hung_op, 0.05)
        assert time.monotonic() - t0 < 0.35
        assert started.wait(0.5)

        followup_t0 = time.monotonic()
        followup_tid = _bounded_call(threading.get_ident, 0.5)
        assert followup_tid != hung_thread_id[0]
        executor.release_all_keys(timeout_sec=0.5)
        executor.close(timeout_sec=0.5)
        assert time.monotonic() - followup_t0 < 0.35
        display.close.assert_called_once()
    finally:
        release_hung.set()


def test_x11_clean_click_and_press_teardown_fast_path_skips_redundant_x11_io(monkeypatch, tmp_path):
    from Xlib.ext import xtest

    executor = GuardedX11Executor(":99", str(tmp_path))
    display = executor._dpy = Mock()
    display.keysym_to_keycode.side_effect = [50, 62, 37, 105, 64, 108, 133, 134]
    display.query_keymap.return_value = bytes(32)
    fake_events: list[tuple[object, object]] = []
    monkeypatch.setattr(xtest, "fake_input", lambda dpy, kind, detail: fake_events.append((kind, detail)))
    monkeypatch.setattr(executor, "capture", lambda: (b"png", 64, 48))
    monkeypatch.setattr(executor, "run_click", lambda x, y: None)
    monkeypatch.setattr(executor, "run_press", lambda key: None)

    # Warmup modifier keycode cache via a strict release
    executor.release_all_keys(strict=True)
    assert display.keysym_to_keycode.call_count == 8

    arbiter = ControlArbiter()
    assert arbiter.attach_workspace("ws-x11-fast", executor, display_str=":99").ok

    for action in ("click", "press"):
        obs = _view(arbiter)
        display.reset_mock()
        display.query_keymap.return_value = bytes(32)
        fake_events.clear()
        if action == "click":
            resp = arbiter.click(obs.view_id, 10, 12, generation=obs.generation)
        else:
            resp = arbiter.press(obs.view_id, "Enter", generation=obs.generation)
        assert resp.ok
        assert display.query_keymap.call_count == 1
        assert display.keysym_to_keycode.call_count == 0
        assert fake_events == []
        assert display.sync.call_count == 0


def test_x11_teardown_falls_back_to_full_release_on_pressed_key_type_text_error_and_strict(monkeypatch, tmp_path):
    from Xlib import X
    from Xlib.ext import xtest

    modifier_codes = (37, 50, 62, 64, 105, 108, 133, 134)
    executor = GuardedX11Executor(":99", str(tmp_path))
    display = executor._dpy = Mock()
    display.keysym_to_keycode.side_effect = [50, 62, 37, 105, 64, 108, 133, 134]
    fake_events: list[tuple[int, int]] = []
    monkeypatch.setattr(xtest, "fake_input", lambda dpy, kind, detail: fake_events.append((kind, detail)))
    monkeypatch.setattr(executor, "capture", lambda: (b"png", 64, 48))
    monkeypatch.setattr(executor, "run_click", lambda x, y: None)
    monkeypatch.setattr(executor, "run_type_text", lambda text: None)

    arbiter = ControlArbiter()
    assert arbiter.attach_workspace("ws-x11-fallback", executor, display_str=":99").ok

    # 1. Clean click with a pressed key in query_keymap falls back to full release + verification
    obs = _view(arbiter)
    pressed = bytearray(32)
    pressed[38 // 8] |= 1 << (38 % 8)
    display.query_keymap.side_effect = [pressed, bytes(32)]
    assert arbiter.click(obs.view_id, 5, 5, generation=obs.generation).ok
    expected_keys = sorted(set(modifier_codes) | {38})
    assert fake_events == [(X.KeyRelease, k) for k in expected_keys] + [(X.ButtonRelease, b) for b in (1, 2, 3)]
    assert display.keysym_to_keycode.call_count == 8
    assert display.query_keymap.call_count == 2
    assert display.sync.call_count == 1

    # 2. type_text always runs strict full release using cached modifiers (0 new keysym lookups)
    obs = _view(arbiter)
    display.reset_mock()
    display.query_keymap.side_effect = [bytes(32), bytes(32)]
    fake_events.clear()
    assert arbiter.type_text(obs.view_id, "hi", generation=obs.generation).ok
    assert fake_events == [(X.KeyRelease, k) for k in modifier_codes] + [(X.ButtonRelease, b) for b in (1, 2, 3)]
    assert display.keysym_to_keycode.call_count == 0
    assert display.query_keymap.call_count == 2
    assert display.sync.call_count == 1

    # 3. Failed click action falls back to strict full release
    obs = _view(arbiter)
    monkeypatch.setattr(executor, "run_click", Mock(side_effect=RuntimeError("boom")))
    display.reset_mock()
    display.query_keymap.side_effect = [bytes(32), bytes(32)]
    fake_events.clear()
    resp = arbiter.click(obs.view_id, 5, 5, generation=obs.generation)
    assert not resp.ok and resp.code == ErrorCode.INTERNAL_ERROR
    assert fake_events == [(X.KeyRelease, k) for k in modifier_codes] + [(X.ButtonRelease, b) for b in (1, 2, 3)]
    assert display.keysym_to_keycode.call_count == 0
    assert display.query_keymap.call_count == 2
    assert display.sync.call_count == 1

    # 4. Direct strict=True and handoff takeover run strict full release
    display.reset_mock()
    display.query_keymap.side_effect = [bytes(32), bytes(32)]
    fake_events.clear()
    assert arbiter.request_takeover("strict_check").ok
    assert fake_events == [(X.KeyRelease, k) for k in modifier_codes] + [(X.ButtonRelease, b) for b in (1, 2, 3)]
    assert display.keysym_to_keycode.call_count == 0
    assert display.query_keymap.call_count == 2
    assert display.sync.call_count == 1

    # 5. _drop_display clears modifier keycode cache so a new Display resolves fresh keycodes
    executor._drop_display()
    new_display = executor._dpy = Mock()
    new_display.keysym_to_keycode.return_value = 77
    new_display.query_keymap.side_effect = [bytes(32), bytes(32)]
    fake_events.clear()
    executor.release_all_keys()
    assert new_display.keysym_to_keycode.call_count == 8
    assert fake_events == [(X.KeyRelease, 77)] + [(X.ButtonRelease, b) for b in (1, 2, 3)]


def test_executor_io_caches_signature_lookup(monkeypatch):
    import inspect
    from collab_os import executor as ex_mod

    ex_mod._callable_io_flags.cache_clear()
    orig_sig = inspect.signature
    sig_calls = 0

    def counting_sig(obj, *args, **kwargs):
        nonlocal sig_calls
        sig_calls += 1
        return orig_sig(obj, *args, **kwargs)

    monkeypatch.setattr(inspect, "signature", counting_sig)
    ex1 = FakeExecutor()
    ex2 = FakeExecutor()
    for _ in range(10):
        ex_mod._executor_io(ex1.release_all_keys, 0.5, strict=False)
        ex_mod._executor_io(ex2.release_all_keys, 0.5, strict=True)
    assert sig_calls == 1
    assert ex1.release_calls == 10 and ex2.release_calls == 10

