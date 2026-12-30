"""离线并发、竞态、一次性 view_id 与代次栅栏单元测试（零外部依赖、可重复复现）。"""

from __future__ import annotations

import builtins
import json
import os
import threading
import time
from pathlib import Path

import pytest

from collab_os.arbiter import ControlArbiter
from collab_os.executor import FakeExecutor
from collab_os.models import ControlState, ErrorCode


def _make_ready_arbiter(
    *,
    handoff_timeout_sec: float = 2.0,
    max_text_len: int = 80,
    log_path: str | None = None,
) -> tuple[ControlArbiter, FakeExecutor, list[str]]:
    stop_calls: list[str] = []
    arbiter = ControlArbiter(
        max_text_len=max_text_len,
        handoff_timeout_sec=handoff_timeout_sec,
        driver_label="offline_pytest",
        trial_label="unit",
        log_path=log_path,
        on_emergency_stop=lambda reason: (stop_calls.append(reason) or {"residual_pids": []}),
    )
    executor = FakeExecutor(width=800, height=600)
    resp = arbiter.attach_workspace("ws-test-1", executor, display_str=":99")
    assert resp.ok and resp.state == ControlState.IDLE
    return arbiter, executor, stop_calls


def test_observe_then_one_shot_view_id_replay_rejected() -> None:
    arbiter, executor, _ = _make_ready_arbiter()

    obs_resp, obs = arbiter.observe("init")
    assert obs_resp.ok and obs is not None
    assert obs_resp.state == ControlState.AGENT_RUNNING
    assert obs.width == 800 and obs.height == 600

    # 首次使用 view_id 成功
    r1 = arbiter.click(obs.view_id, 120, 80, generation=obs.generation)
    assert r1.ok and r1.code == ErrorCode.OK
    assert executor.ops == [("click", (120, 80))]
    assert executor.release_calls >= 1

    # 立刻重放已消费的同一个 view_id 必须拒绝 STALE_VIEW
    r2 = arbiter.click(obs.view_id, 120, 80, generation=obs.generation)
    assert not r2.ok and r2.code == ErrorCode.STALE_VIEW
    assert len(executor.ops) == 1

    # 重新 observe 后拿到新 view_id 才能继续操作
    obs_resp2, obs2 = arbiter.observe("after_click")
    assert obs_resp2.ok and obs2 is not None
    assert obs2.view_id != obs.view_id
    r3 = arbiter.type_text(obs2.view_id, "周五上午", generation=obs2.generation)
    assert r3.ok and executor.document_text == "周五上午"


def test_stale_late_action_after_takeover_and_handback_morning_to_afternoon() -> None:
    """核心“上午变下午”对照实验：旧代次迟到请求 100% 被拒，人工修改完整保留。"""
    arbiter, executor, _ = _make_ready_arbiter()

    # 1. Agent 初始写入“周五上午”
    _, obs1 = arbiter.observe("step1")
    assert obs1 is not None
    assert arbiter.type_text(obs1.view_id, "周五上午", generation=obs1.generation).ok
    assert executor.document_text == "周五上午"

    # 2. Agent 再次观察拿到旧令牌 (stale_vid, stale_gen)，但动作延迟投递
    _, obs_stale = arbiter.observe("before_takeover")
    assert obs_stale is not None
    stale_vid = obs_stale.view_id
    stale_gen = obs_stale.generation

    # 3. 人工点击接管 → 把正文改成“周五下午” → 点击交还
    tk = arbiter.request_takeover("human_edit")
    assert tk.ok and tk.state == ControlState.HUMAN_CONTROL
    assert tk.generation == stale_gen + 1

    # 模拟人工修改窗口内容
    executor.document_text = "周五下午"

    hb = arbiter.handback()
    assert hb.ok and hb.state == ControlState.AGENT_RUNNING
    assert hb.generation == tk.generation + 1
    assert arbiter.snapshot()["must_observe"] is True

    # 4. 迟到旧请求带着旧 generation 到达 → 必须返回 STALE_GENERATION
    late_with_gen = arbiter.type_text(stale_vid, "迟到覆盖1", generation=stale_gen)
    assert not late_with_gen.ok and late_with_gen.code == ErrorCode.STALE_GENERATION
    assert executor.document_text == "周五下午"

    # 5. 即使迟到请求省略了 generation 只带旧 view_id，也能根据历史签发记录返回 STALE_GENERATION
    late_vid_only = arbiter.type_text(stale_vid, "迟到覆盖2")
    assert not late_vid_only.ok and late_vid_only.code == ErrorCode.STALE_GENERATION
    assert executor.document_text == "周五下午"

    # 6. 重新 observe 后，新请求正常执行并保留人工修改
    _, obs_fresh = arbiter.observe("after_handback")
    assert obs_fresh is not None and obs_fresh.generation == hb.generation
    assert arbiter.press(obs_fresh.view_id, "Enter", generation=obs_fresh.generation).ok

    _, obs_fresh2 = arbiter.observe("before_second_line")
    assert obs_fresh2 is not None
    assert arbiter.type_text(obs_fresh2.view_id, "待确认", generation=obs_fresh2.generation).ok
    assert executor.document_text == "周五下午\n待确认"


def test_takeover_waits_for_inflight_action_and_blocks_20_requests_during_human_control() -> None:
    """E2 核心竞态测试：在途动作执行期间点接管，新请求立刻被拒，待在途收尾释键后才开放人工。"""
    arbiter, executor, _ = _make_ready_arbiter()
    _, obs = arbiter.observe("ready")
    assert obs is not None

    entered = threading.Event()
    release_gate = threading.Event()
    executor.on_action_enter = entered
    executor.action_gate = release_gate

    op_result: dict[str, object] = {}
    takeover_result: dict[str, object] = {}

    def _run_slow_op() -> None:
        op_result["resp"] = arbiter.type_text(obs.view_id, "短文本", generation=obs.generation)

    def _run_takeover() -> None:
        takeover_result["resp"] = arbiter.request_takeover("mid_action")

    t_op = threading.Thread(target=_run_slow_op)
    t_op.start()
    assert entered.wait(timeout=2.0), "在途动作未进入执行器"

    # 此时锁已释放，接管线程应立即拿到锁切 HANDOFF_PENDING 并进入 wait
    t_tk = threading.Thread(target=_run_takeover)
    t_tk.start()

    deadline = time.monotonic() + 2.0
    while arbiter.snapshot()["state"] != ControlState.HANDOFF_PENDING.value and time.monotonic() < deadline:
        time.sleep(0.01)
    assert arbiter.snapshot()["state"] == ControlState.HANDOFF_PENDING.value
    assert t_tk.is_alive(), "在途动作尚未结束，接管线程绝不能提前开放 HUMAN_CONTROL"

    # HANDOFF_PENDING 期间并发新请求必须立刻被拒（绝不阻塞）
    interloper = arbiter.click(obs.view_id, 10, 10, generation=obs.generation)
    assert not interloper.ok and interloper.code == ErrorCode.HUMAN_IN_CONTROL

    # 放行在途动作收尾
    release_gate.set()
    t_op.join(timeout=2.0)
    t_tk.join(timeout=2.0)

    assert op_result["resp"].ok  # type: ignore[attr-defined]
    assert takeover_result["resp"].ok  # type: ignore[attr-defined]
    assert takeover_result["resp"].state == ControlState.HUMAN_CONTROL  # type: ignore[attr-defined]
    assert executor.release_calls >= 2  # 动作 finally 释键 + 接管兜底释键

    # 重复点击接管幂等
    dup = arbiter.request_takeover("duplicate")
    assert dup.ok and dup.state == ControlState.HUMAN_CONTROL

    # 人工状态连续发 20 条 Agent 请求，必须 20/20 拒绝且正文无新增写入
    before_text = executor.document_text
    rejected = 0
    for i in range(20):
        r = arbiter.type_text(obs.view_id, f"spam-{i}", generation=dup.generation)
        if not r.ok and r.code == ErrorCode.HUMAN_IN_CONTROL:
            rejected += 1
    assert rejected == 20
    assert executor.document_text == before_text


def test_takeover_timeout_triggers_emergency_stop_fail_closed() -> None:
    """在途动作超时卡死时，接管绝不假报成功，必须转急停回收。"""
    arbiter, executor, stop_calls = _make_ready_arbiter(handoff_timeout_sec=0.18)
    _, obs = arbiter.observe("init")
    assert obs is not None

    entered = threading.Event()
    stuck_gate = threading.Event()
    executor.on_action_enter = entered
    executor.action_gate = stuck_gate

    t_op = threading.Thread(target=lambda: arbiter.click(obs.view_id, 20, 20, generation=obs.generation))
    t_op.start()
    assert entered.wait(timeout=2.0)

    tk = arbiter.request_takeover("stuck_test")
    assert not tk.ok
    assert tk.code == ErrorCode.HANDOFF_TIMEOUT
    assert tk.state == ControlState.STOPPED
    assert "handoff_timeout" in stop_calls

    stuck_gate.set()
    t_op.join(timeout=2.0)


def test_emergency_stop_wakes_pending_takeover_immediately() -> None:
    """等待交接时触发急停，必须立刻唤醒等待者且无死锁。"""
    arbiter, executor, stop_calls = _make_ready_arbiter(handoff_timeout_sec=5.0)
    _, obs = arbiter.observe("init")
    assert obs is not None

    entered = threading.Event()
    gate = threading.Event()
    executor.on_action_enter = entered
    executor.action_gate = gate

    t_op = threading.Thread(target=lambda: arbiter.click(obs.view_id, 30, 30, generation=obs.generation))
    t_op.start()
    assert entered.wait(timeout=2.0)

    tk_holder: dict[str, object] = {}
    t_tk = threading.Thread(target=lambda: tk_holder.setdefault("resp", arbiter.request_takeover("wait_stop")))
    t_tk.start()

    deadline = time.monotonic() + 2.0
    while arbiter.snapshot()["state"] != ControlState.HANDOFF_PENDING.value and time.monotonic() < deadline:
        time.sleep(0.01)

    t0 = time.monotonic()
    st = arbiter.emergency_stop("urgent_stop")
    t_tk.join(timeout=1.5)
    elapsed = time.monotonic() - t0

    assert st.state == ControlState.STOPPED
    assert not t_tk.is_alive(), "急停未唤醒 HANDOFF_PENDING 等待者"
    assert elapsed < 1.0
    assert tk_holder["resp"].code == ErrorCode.STOPPED  # type: ignore[attr-defined]
    assert "urgent_stop" in stop_calls

    gate.set()
    t_op.join(timeout=2.0)


def test_observe_discarded_when_takeover_happens_mid_capture() -> None:
    """锁外截屏期间若发生接管，提交前二次检查必须丢弃过时截图。"""
    arbiter, executor, _ = _make_ready_arbiter()
    cap_entered = threading.Event()
    cap_gate = threading.Event()
    executor.on_capture_enter = cap_entered
    executor.capture_gate = cap_gate

    obs_out: dict[str, object] = {}
    t_obs = threading.Thread(target=lambda: obs_out.setdefault("res", arbiter.observe("slow_cap")))
    t_obs.start()
    assert cap_entered.wait(timeout=2.0)

    tk = arbiter.request_takeover("mid_capture")
    assert tk.ok and tk.state == ControlState.HUMAN_CONTROL

    cap_gate.set()
    t_obs.join(timeout=2.0)
    resp, obs = obs_out["res"]  # type: ignore[misc]
    assert not resp.ok and resp.code == ErrorCode.HUMAN_IN_CONTROL
    assert obs is None


def test_input_validation_text_too_long_and_key_whitelist(tmp_path: Path) -> None:
    log_file = tmp_path / "events.jsonl"
    arbiter, executor, _ = _make_ready_arbiter(max_text_len=10, log_path=str(log_file))
    _, obs = arbiter.observe("validate")
    assert obs is not None

    # 超长文本、换行、控制字符必须被拒绝，且不得消费 view_id、不得写入窗口
    r_long = arbiter.type_text(obs.view_id, "这是一个超过十个字符的长文本", generation=obs.generation)
    assert not r_long.ok and r_long.code == ErrorCode.TEXT_TOO_LONG

    r_nl = arbiter.type_text(obs.view_id, "第一行\n第二行", generation=obs.generation)
    assert not r_nl.ok and r_nl.code == ErrorCode.TEXT_TOO_LONG

    # 危险组合键与非白名单按键必须被拒绝
    for bad_key in ("Alt+F4", "ctrl+q", "Super_L", "F12", "a"):
        rk = arbiter.press(obs.view_id, bad_key, generation=obs.generation)
        assert not rk.ok and rk.code == ErrorCode.INVALID_INPUT

    # 越界坐标必须被拒绝
    rc = arbiter.click(obs.view_id, 9999, 10, generation=obs.generation)
    assert not rc.ok and rc.code == ErrorCode.INVALID_INPUT

    assert executor.document_text == ""
    # 上述输入校验失败未消费 view_id，紧接着合法短文本应能正常执行
    r_ok = arbiter.type_text(obs.view_id, "短文本", generation=obs.generation)
    assert r_ok.ok and executor.document_text == "短文本"

    # 验证 JSONL 审计日志可解析且字段齐全
    lines = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) >= 5
    for field in ("trial", "driver", "workspace_id", "pid", "generation", "view_id", "event", "monotonic_ts", "code"):
        assert field in lines[-1]


def test_audit_log_reuses_persistent_handle_and_flushes_immediately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_dir = tmp_path / "audit"
    log_file = log_dir / "events.jsonl"
    real_open = builtins.open
    real_makedirs = os.makedirs
    open_calls = 0
    makedirs_calls = 0

    def counting_open(file, *args, **kwargs):
        nonlocal open_calls
        if str(file) == str(log_file):
            open_calls += 1
        return real_open(file, *args, **kwargs)

    def counting_makedirs(name, *args, **kwargs):
        nonlocal makedirs_calls
        if os.path.abspath(str(name)) == os.path.abspath(str(log_dir)):
            makedirs_calls += 1
        return real_makedirs(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    monkeypatch.setattr(os, "makedirs", counting_makedirs)

    arbiter, _, _ = _make_ready_arbiter(log_path=str(log_file))
    try:
        first_fp = arbiter._log_fp
        assert first_fp is not None and not first_fp.closed
        assert open_calls == 1 and makedirs_calls == 1

        for i in range(5):
            _, obs = arbiter.observe(f"step-{i}")
            assert obs is not None
            resp = arbiter.click(obs.view_id, 10 + i, 20 + i, generation=obs.generation)
            assert resp.ok

        # 多次事件期间复用同一个打开句柄，且不重复调用 makedirs / open
        assert arbiter._log_fp is first_fp
        assert open_calls == 1 and makedirs_calls == 1

        # 未调用 close() 时，每一条 JSONL 行也应立即对外部读取可见
        lines = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(lines) == len(arbiter.recent_events(limit=100))
        assert lines[-1]["event"] == "click_done"
    finally:
        arbiter.close()


def test_audit_log_close_is_idempotent_and_lazily_reopens(tmp_path: Path) -> None:
    log_file = tmp_path / "events.jsonl"
    arbiter, _, _ = _make_ready_arbiter(log_path=str(log_file))
    try:
        _, obs = arbiter.observe("before-close")
        assert obs is not None
        first_fp = arbiter._log_fp
        assert first_fp is not None and not first_fp.closed

        arbiter.emergency_stop("done")
        arbiter.close()
        assert first_fp.closed
        assert arbiter._log_fp is None and arbiter._log_stat is None

        # 重复 close 必须幂等安全
        arbiter.close()
        lines_before = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert lines_before[-1]["event"] == "emergency_stop"

        # 停止并 close 后再次挂载工作区，应按需以追加模式重新打开且不截断旧日志
        reattach = arbiter.attach_workspace("ws-test-2", FakeExecutor(width=800, height=600), display_str=":99")
        assert reattach.ok
        assert arbiter._log_fp is not None and arbiter._log_fp is not first_fp and not arbiter._log_fp.closed

        lines_after = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(lines_after) == len(lines_before) + 1
        assert lines_after[: len(lines_before)] == lines_before
        assert lines_after[-1]["workspace_id"] == "ws-test-2"
    finally:
        arbiter.close()
