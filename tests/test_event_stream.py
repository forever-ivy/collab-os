"""UI 游标、动作遥测与交接并发回归，无需 Qt 或 X11。"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from itertools import pairwise

import pytest

from collab_os.arbiter import ControlArbiter
from collab_os.executor import FakeExecutor
from collab_os.models import ErrorCode, UiEventBatch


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
