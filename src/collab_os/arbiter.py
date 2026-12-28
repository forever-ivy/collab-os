"""五态控制权仲裁器：RLock + Condition 两段锁、一次性 view_id 与代次栅栏。"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections import deque
from typing import Any, Callable

from .executor import DesktopExecutor, DisplayUnavailableError
from .models import (
    ControlState,
    ErrorCode,
    EventRecord,
    Observation,
    ToolResponse,
    normalize_key,
    validate_short_text,
)


class ControlArbiter:
    """严格遵循“锁内改账本、锁外做 I/O”原则的控制权仲裁器。"""

    def __init__(
        self,
        *,
        max_text_len: int = 80,
        handoff_timeout_sec: float = 2.0,
        driver_label: str = "offline",
        trial_label: str = "default",
        log_path: str | None = None,
        on_emergency_stop: Callable[[str], dict[str, Any] | None] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)

        self._max_text_len = max_text_len
        self._handoff_timeout_sec = handoff_timeout_sec
        self._driver_label = driver_label
        self._trial_label = trial_label
        self._on_emergency_stop = on_emergency_stop

        # 受 _lock / _cond 保护的共享状态字段
        self._state: ControlState = ControlState.STOPPED
        self._workspace_id: str = ""
        self._display_str: str = ""
        self._generation: int = 0
        self._latest_view_id: str | None = None
        self._view_consumed: bool = False
        self._must_observe: bool = True
        self._inflight_op_id: str | None = None
        self._stop_reason: str = "not_started"
        self._last_reject_reason: str = ""
        self._last_capture_size: tuple[int, int] | None = None
        self._executor: DesktopExecutor | None = None

        # 记录历史签发过的 view_id → (workspace_id, generation)，用于精准区分 STALE_GENERATION 与 STALE_VIEW
        self._view_history: dict[str, tuple[str, int]] = {}
        self._view_history_order: deque[str] = deque(maxlen=200)

        # 事件日志独立锁（日志写盘绝不在仲裁器锁内执行）
        self._log_lock = threading.Lock()
        self._log_path = log_path
        self._events: deque[EventRecord] = deque(maxlen=500)

    def set_context_labels(self, *, trial: str | None = None, driver: str | None = None) -> None:
        if trial is not None:
            self._trial_label = trial
        if driver is not None:
            self._driver_label = driver

    def set_emergency_stop_callback(
        self,
        cb: Callable[[str], dict[str, Any] | None] | None,
    ) -> None:
        self._on_emergency_stop = cb

    def _emit_event(
        self,
        *,
        event: str,
        code: ErrorCode,
        state: ControlState,
        generation: int,
        workspace_id: str,
        view_id: str = "",
        actual_text: str = "",
        exit_status: int | None = None,
        detail: str = "",
    ) -> None:
        rec = EventRecord(
            trial=self._trial_label,
            driver=self._driver_label,
            workspace_id=workspace_id,
            pid=os.getpid(),
            generation=generation,
            view_id=view_id,
            event=event,
            monotonic_ts=round(time.monotonic(), 6),
            code=code.value,
            state=state.value,
            actual_text=actual_text,
            exit_status=exit_status,
            detail=detail,
        )
        with self._log_lock:
            self._events.append(rec)
            if self._log_path:
                os.makedirs(os.path.dirname(os.path.abspath(self._log_path)), exist_ok=True)
                with open(self._log_path, "a", encoding="utf-8") as fp:
                    fp.write(rec.to_json() + "\n")

    def recent_events(self, limit: int = 100) -> list[EventRecord]:
        with self._log_lock:
            items = list(self._events)
        return items[-limit:]

    def snapshot(self) -> dict[str, Any]:
        """返回供控制窗与测试查询的线程安全只读快照。"""
        with self._cond:
            return {
                "state": self._state.value,
                "workspace_id": self._workspace_id,
                "display": self._display_str,
                "generation": self._generation,
                "latest_view_id": self._latest_view_id,
                "view_consumed": self._view_consumed,
                "must_observe": self._must_observe,
                "inflight_op_id": self._inflight_op_id,
                "stop_reason": self._stop_reason,
                "last_reject_reason": self._last_reject_reason,
                "screen_size": list(self._last_capture_size) if self._last_capture_size else None,
            }

    def attach_workspace(
        self,
        workspace_id: str,
        executor: DesktopExecutor,
        *,
        display_str: str = "",
    ) -> ToolResponse:
        """将已就绪的新工作区与执行器挂载到仲裁器，进入 IDLE 状态。"""
        with self._cond:
            if self._state != ControlState.STOPPED:
                return ToolResponse(
                    ok=False,
                    code=ErrorCode.INVALID_STATE,
                    state=self._state,
                    generation=self._generation,
                    message="已有活动工作区，请先急停后再启动新工作区",
                )
            self._workspace_id = workspace_id
            self._display_str = display_str
            self._executor = executor
            self._generation += 1
            self._latest_view_id = None
            self._view_consumed = False
            self._must_observe = True
            self._inflight_op_id = None
            self._stop_reason = ""
            self._last_reject_reason = ""
            self._last_capture_size = None
            self._state = ControlState.IDLE
            gen = self._generation
            self._cond.notify_all()

        self._emit_event(
            event="workspace_attached",
            code=ErrorCode.OK,
            state=ControlState.IDLE,
            generation=gen,
            workspace_id=workspace_id,
            detail=f"display={display_str}",
        )
        return ToolResponse(
            ok=True,
            code=ErrorCode.OK,
            state=ControlState.IDLE,
            generation=gen,
            message="工作区已就绪，请先执行 observe",
            data={"workspace_id": workspace_id, "display": display_str},
        )

    def observe(self, reason: str = "") -> tuple[ToolResponse, Observation | None]:
        """在锁外截取任务窗口，提交前复核工作区与代次未变化，签发一次性 view_id。"""
        with self._cond:
            ws_id = self._workspace_id
            gen = self._generation
            state = self._state
            executor = self._executor

            if state == ControlState.STOPPED or executor is None:
                self._last_reject_reason = ErrorCode.STOPPED.value
                resp = ToolResponse(
                    ok=False,
                    code=ErrorCode.STOPPED,
                    state=state,
                    generation=gen,
                    message="工作区已停止，请重新启动工作区",
                )
                self._emit_event(
                    event="observe_rejected",
                    code=ErrorCode.STOPPED,
                    state=state,
                    generation=gen,
                    workspace_id=ws_id,
                    detail=reason,
                )
                return resp, None

            if state in (ControlState.HANDOFF_PENDING, ControlState.HUMAN_CONTROL):
                self._last_reject_reason = ErrorCode.HUMAN_IN_CONTROL.value
                resp = ToolResponse(
                    ok=False,
                    code=ErrorCode.HUMAN_IN_CONTROL,
                    state=state,
                    generation=gen,
                    message="当前处于人工接管状态，已拒绝 Agent 观察",
                )
                self._emit_event(
                    event="observe_rejected",
                    code=ErrorCode.HUMAN_IN_CONTROL,
                    state=state,
                    generation=gen,
                    workspace_id=ws_id,
                    detail=reason,
                )
                return resp, None

            if state not in (ControlState.IDLE, ControlState.AGENT_RUNNING):
                resp = ToolResponse(
                    ok=False,
                    code=ErrorCode.INVALID_STATE,
                    state=state,
                    generation=gen,
                    message=f"当前状态 {state.value} 不允许 observe",
                )
                return resp, None

            snap_ws_id = ws_id
            snap_gen = gen

        # 锁外截屏（绝不持锁做 X11 I/O）
        try:
            png_bytes, width, height = executor.capture()
        except DisplayUnavailableError as exc:
            with self._cond:
                cur_state = self._state
                cur_gen = self._generation
                self._last_reject_reason = ErrorCode.DISPLAY_UNAVAILABLE.value
            self._emit_event(
                event="observe_failed",
                code=ErrorCode.DISPLAY_UNAVAILABLE,
                state=cur_state,
                generation=cur_gen,
                workspace_id=snap_ws_id,
                detail=str(exc),
            )
            return (
                ToolResponse(
                    ok=False,
                    code=ErrorCode.DISPLAY_UNAVAILABLE,
                    state=cur_state,
                    generation=cur_gen,
                    message=str(exc),
                ),
                None,
            )

        # 二次拿锁校验：截屏期间如果发生接管、急停或换工作区，必须丢弃脏截图！
        with self._cond:
            if (
                self._state == ControlState.STOPPED
                or self._workspace_id != snap_ws_id
                or self._generation != snap_gen
                or self._state not in (ControlState.IDLE, ControlState.AGENT_RUNNING)
            ):
                rej_code = (
                    ErrorCode.STOPPED
                    if self._state == ControlState.STOPPED
                    else ErrorCode.HUMAN_IN_CONTROL
                    if self._state in (ControlState.HANDOFF_PENDING, ControlState.HUMAN_CONTROL)
                    else ErrorCode.STALE_GENERATION
                )
                self._last_reject_reason = rej_code.value
                cur_state = self._state
                cur_gen = self._generation
                cur_ws = self._workspace_id
                resp = ToolResponse(
                    ok=False,
                    code=rej_code,
                    state=cur_state,
                    generation=cur_gen,
                    message="截屏期间控制权或工作区状态已变更，已丢弃过时截图",
                )
                self._emit_event(
                    event="observe_discarded",
                    code=rej_code,
                    state=cur_state,
                    generation=cur_gen,
                    workspace_id=cur_ws,
                    detail=f"snap_gen={snap_gen}",
                )
                return resp, None

            view_id = f"v-{uuid.uuid4().hex[:8]}"
            self._latest_view_id = view_id
            self._view_consumed = False
            self._must_observe = False
            self._last_capture_size = (width, height)
            if self._state == ControlState.IDLE:
                self._state = ControlState.AGENT_RUNNING
            self._record_view_history_locked(view_id, snap_ws_id, self._generation)
            final_state = self._state
            final_gen = self._generation
            self._cond.notify_all()

        obs = Observation(
            workspace_id=snap_ws_id,
            generation=final_gen,
            view_id=view_id,
            width=width,
            height=height,
            png_bytes=png_bytes,
        )
        self._emit_event(
            event="observe_ok",
            code=ErrorCode.OK,
            state=final_state,
            generation=final_gen,
            workspace_id=snap_ws_id,
            view_id=view_id,
            detail=f"{width}x{height} reason={reason}",
        )
        return (
            ToolResponse(
                ok=True,
                code=ErrorCode.OK,
                state=final_state,
                generation=final_gen,
                message="观察成功，请携带此一次性 view_id 与 generation 执行下一步短动作",
                data={
                    "workspace_id": snap_ws_id,
                    "generation": final_gen,
                    "view_id": view_id,
                    "width": width,
                    "height": height,
                },
            ),
            obs,
        )

    def _record_view_history_locked(self, view_id: str, workspace_id: str, generation: int) -> None:
        if len(self._view_history_order) == self._view_history_order.maxlen:
            evicted = self._view_history_order.popleft()
            self._view_history.pop(evicted, None)
        self._view_history_order.append(view_id)
        self._view_history[view_id] = (workspace_id, generation)

    def click(
        self,
        view_id: str,
        x: int,
        y: int,
        *,
        generation: int | None = None,
    ) -> ToolResponse:
        if not isinstance(x, int) or not isinstance(y, int) or isinstance(x, bool) or isinstance(y, bool):
            return self._reject_input("click", view_id, ErrorCode.INVALID_INPUT, "x 与 y 必须为整数像素坐标")
        with self._cond:
            cap_size = self._last_capture_size
        if cap_size is not None:
            w, h = cap_size
            if x < 0 or y < 0 or x >= w or y >= h:
                return self._reject_input(
                    "click",
                    view_id,
                    ErrorCode.INVALID_INPUT,
                    f"坐标 ({x}, {y}) 超出当前截图边界 {w}x{h}",
                )
        elif x < 0 or y < 0:
            return self._reject_input("click", view_id, ErrorCode.INVALID_INPUT, "坐标不能为负数")

        return self._authorize_and_run(
            op_name="click",
            view_id=view_id,
            generation=generation,
            detail=f"x={x},y={y}",
            runner=lambda ex: ex.run_click(x, y),
            result_data={"x": x, "y": y},
        )

    def type_text(
        self,
        view_id: str,
        text: str,
        *,
        generation: int | None = None,
    ) -> ToolResponse:
        err_code, err_msg = validate_short_text(text, max_len=self._max_text_len)
        if err_code is not None:
            return self._reject_input("type_text", view_id, err_code, err_msg)
        return self._authorize_and_run(
            op_name="type_text",
            view_id=view_id,
            generation=generation,
            detail=f"len={len(text)}",
            runner=lambda ex: ex.run_type_text(text),
            result_data={"text": text, "length": len(text)},
            actual_text=text,
        )

    def press(
        self,
        view_id: str,
        key: str,
        *,
        generation: int | None = None,
    ) -> ToolResponse:
        mapped = normalize_key(key)
        if mapped is None:
            return self._reject_input(
                "press",
                view_id,
                ErrorCode.INVALID_INPUT,
                f"按键 {key!r} 不在安全单键白名单内（禁止组合键与危险快捷键）",
            )
        keysym_name, _ = mapped
        return self._authorize_and_run(
            op_name="press",
            view_id=view_id,
            generation=generation,
            detail=f"key={keysym_name}",
            runner=lambda ex: ex.run_press(keysym_name),
            result_data={"key": keysym_name},
        )

    def _reject_input(self, op_name: str, view_id: str, code: ErrorCode, msg: str) -> ToolResponse:
        with self._cond:
            state = self._state
            gen = self._generation
            ws_id = self._workspace_id
            self._last_reject_reason = code.value
        self._emit_event(
            event=f"{op_name}_rejected",
            code=code,
            state=state,
            generation=gen,
            workspace_id=ws_id,
            view_id=view_id if isinstance(view_id, str) else "",
            detail=msg,
        )
        return ToolResponse(ok=False, code=code, state=state, generation=gen, message=msg)

    def _authorize_and_run(
        self,
        *,
        op_name: str,
        view_id: str,
        generation: int | None,
        detail: str,
        runner: Callable[[DesktopExecutor], None],
        result_data: dict[str, Any],
        actual_text: str = "",
    ) -> ToolResponse:
        """两段锁写动作执行：Phase 1 锁内查账+消费编号+占在途槽 → 锁外执行+释键 → Phase 2 锁内清槽+广播。"""
        if not isinstance(view_id, str) or not view_id.strip():
            return self._reject_input(op_name, "", ErrorCode.INVALID_INPUT, "必须提供有效的 view_id")

        with self._cond:
            ws_id = self._workspace_id
            cur_gen = self._generation
            cur_state = self._state
            executor = self._executor

            reject_code: ErrorCode | None = None
            reject_msg = ""

            if cur_state == ControlState.STOPPED or executor is None:
                reject_code = ErrorCode.STOPPED
                reject_msg = "工作区已停止，拒绝执行动作"
            elif cur_state in (ControlState.HANDOFF_PENDING, ControlState.HUMAN_CONTROL):
                reject_code = ErrorCode.HUMAN_IN_CONTROL
                reject_msg = "当前为人工接管状态，所有 Agent 动作已被拦截"
            elif cur_state != ControlState.AGENT_RUNNING:
                reject_code = ErrorCode.INVALID_STATE
                reject_msg = f"当前状态 {cur_state.value} 不允许写操作，请先 observe"
            elif generation is not None and generation != cur_gen:
                reject_code = ErrorCode.STALE_GENERATION
                reject_msg = f"请求代次 {generation} 已过期（当前代次 {cur_gen}），请重新 observe"
            else:
                hist = self._view_history.get(view_id)
                if hist is not None and (hist[0] != ws_id or hist[1] != cur_gen):
                    reject_code = ErrorCode.STALE_GENERATION
                    reject_msg = f"view_id={view_id} 属于旧工作区或旧代次 {hist[1]}（当前 {cur_gen}），已拦截迟到动作"
                elif self._must_observe and view_id != self._latest_view_id:
                    reject_code = ErrorCode.MUST_OBSERVE if hist is None else ErrorCode.STALE_VIEW
                    reject_msg = "控制权交接或上一步动作后必须先重新 observe"
                elif view_id != self._latest_view_id or self._view_consumed:
                    reject_code = ErrorCode.STALE_VIEW
                    reject_msg = f"view_id={view_id} 已消费或已过期，请先重新 observe"
                elif self._must_observe:
                    reject_code = ErrorCode.MUST_OBSERVE
                    reject_msg = "请先重新 observe 后再执行动作"
                elif self._inflight_op_id is not None:
                    reject_code = ErrorCode.BUSY
                    reject_msg = f"已有在途动作 {self._inflight_op_id} 正在执行，拒绝并发积压"

            if reject_code is not None:
                self._last_reject_reason = reject_code.value
                self._emit_event(
                    event=f"{op_name}_rejected",
                    code=reject_code,
                    state=cur_state,
                    generation=cur_gen,
                    workspace_id=ws_id,
                    view_id=view_id,
                    detail=f"{detail} | {reject_msg}",
                )
                return ToolResponse(
                    ok=False,
                    code=reject_code,
                    state=cur_state,
                    generation=cur_gen,
                    message=reject_msg,
                )

            # 原子消费一次性 view_id 并占住唯一在途动作槽位
            op_id = f"{op_name}-{uuid.uuid4().hex[:6]}"
            self._view_consumed = True
            self._inflight_op_id = op_id
            op_gen = cur_gen
            op_ws = ws_id

        self._emit_event(
            event=f"{op_name}_authorized",
            code=ErrorCode.OK,
            state=ControlState.AGENT_RUNNING,
            generation=op_gen,
            workspace_id=op_ws,
            view_id=view_id,
            detail=f"op_id={op_id} {detail}",
        )

        # 锁外执行 X11 短动作，并在 finally 中释放按键 + 清空在途槽 + 唤醒接管等待者
        exec_error: tuple[ErrorCode, str] | None = None
        try:
            runner(executor)
        except DisplayUnavailableError as exc:
            exec_error = (ErrorCode.DISPLAY_UNAVAILABLE, str(exc))
        except Exception as exc:
            exec_error = (ErrorCode.INTERNAL_ERROR, f"执行 {op_name} 异常: {exc}")
        finally:
            try:
                executor.release_all_keys()
            except Exception:
                pass
            with self._cond:
                self._inflight_op_id = None
                self._must_observe = True
                if exec_error is not None:
                    self._last_reject_reason = exec_error[0].value
                post_state = self._state
                post_gen = self._generation
                self._cond.notify_all()

        if exec_error is not None:
            err_code, err_msg = exec_error
            self._emit_event(
                event=f"{op_name}_failed",
                code=err_code,
                state=post_state,
                generation=post_gen,
                workspace_id=op_ws,
                view_id=view_id,
                detail=err_msg,
            )
            return ToolResponse(
                ok=False,
                code=err_code,
                state=post_state,
                generation=post_gen,
                message=err_msg,
            )

        self._emit_event(
            event=f"{op_name}_done",
            code=ErrorCode.OK,
            state=post_state,
            generation=post_gen,
            workspace_id=op_ws,
            view_id=view_id,
            actual_text=actual_text,
            detail=f"op_id={op_id} {detail}",
        )
        return ToolResponse(
            ok=True,
            code=ErrorCode.OK,
            state=post_state,
            generation=post_gen,
            message=f"{op_name} 执行完成，下一步请先重新 observe",
            data={"op_id": op_id, **result_data},
        )

    def request_takeover(self, reason: str = "ui_button") -> ToolResponse:
        """人工点击“人工接管”：拒收新动作 → 条件变量等待在途短动作收尾 → 锁外释键 → 递增代次开放人工。"""
        deadline = time.monotonic() + self._handoff_timeout_sec
        with self._cond:
            ws_id = self._workspace_id
            if self._state == ControlState.STOPPED:
                return ToolResponse(
                    ok=False,
                    code=ErrorCode.STOPPED,
                    state=self._state,
                    generation=self._generation,
                    message="工作区已停止，无法接管",
                )
            if self._state == ControlState.HUMAN_CONTROL:
                return ToolResponse(
                    ok=True,
                    code=ErrorCode.OK,
                    state=self._state,
                    generation=self._generation,
                    message="当前已是人工可操作状态",
                )
            if self._state == ControlState.HANDOFF_PENDING:
                # 另一个线程已在等待交接，跟随等待直至进入 HUMAN_CONTROL 或 STOPPED
                while self._state == ControlState.HANDOFF_PENDING:
                    remain = deadline - time.monotonic()
                    if remain <= 0:
                        return self.emergency_stop("handoff_timeout")
                    self._cond.wait(timeout=min(0.5, remain))
                return ToolResponse(
                    ok=(self._state == ControlState.HUMAN_CONTROL),
                    code=ErrorCode.OK if self._state == ControlState.HUMAN_CONTROL else ErrorCode.STOPPED,
                    state=self._state,
                    generation=self._generation,
                    message="人工可操作" if self._state == ControlState.HUMAN_CONTROL else "交接期间工作区已停止",
                )
            if self._state not in (ControlState.IDLE, ControlState.AGENT_RUNNING):
                return ToolResponse(
                    ok=False,
                    code=ErrorCode.INVALID_STATE,
                    state=self._state,
                    generation=self._generation,
                    message=f"当前状态 {self._state.value} 不能发起接管",
                )

            self._state = ControlState.HANDOFF_PENDING
            pending_gen = self._generation
            executor = self._executor
            self._cond.notify_all()

            while self._inflight_op_id is not None and self._state == ControlState.HANDOFF_PENDING:
                remain = deadline - time.monotonic()
                if remain <= 0:
                    # 在途动作超时未返回：绝不假报接管成功，立即转急停回收！
                    stop_resp = self.emergency_stop("handoff_timeout")
                    return ToolResponse(
                        ok=False,
                        code=ErrorCode.HANDOFF_TIMEOUT,
                        state=stop_resp.state,
                        generation=stop_resp.generation,
                        message="等待在途短动作收尾超时，已自动触发急停回收工作区",
                        data=stop_resp.data,
                    )
                self._cond.wait(timeout=min(0.5, remain))

            if self._state == ControlState.STOPPED:
                return ToolResponse(
                    ok=False,
                    code=ErrorCode.STOPPED,
                    state=self._state,
                    generation=self._generation,
                    message="等待交接期间工作区已停止",
                )

        self._emit_event(
            event="takeover_pending_drained",
            code=ErrorCode.OK,
            state=ControlState.HANDOFF_PENDING,
            generation=pending_gen,
            workspace_id=ws_id,
            detail=reason,
        )

        # 锁外兜底释放按键
        if executor is not None:
            try:
                executor.release_all_keys()
            except Exception:
                pass

        # 二次拿锁确认未在释键期间发生急停，随后递增代次并开放人工操作
        with self._cond:
            if self._state != ControlState.HANDOFF_PENDING:
                return ToolResponse(
                    ok=False,
                    code=ErrorCode.STOPPED if self._state == ControlState.STOPPED else ErrorCode.INVALID_STATE,
                    state=self._state,
                    generation=self._generation,
                    message="释键期间工作区状态已变更",
                )
            self._generation += 1
            self._latest_view_id = None
            self._view_consumed = False
            self._must_observe = True
            self._state = ControlState.HUMAN_CONTROL
            new_gen = self._generation
            self._cond.notify_all()

        self._emit_event(
            event="takeover_ready",
            code=ErrorCode.OK,
            state=ControlState.HUMAN_CONTROL,
            generation=new_gen,
            workspace_id=ws_id,
            detail=reason,
        )
        return ToolResponse(
            ok=True,
            code=ErrorCode.OK,
            state=ControlState.HUMAN_CONTROL,
            generation=new_gen,
            message="人工可操作（在途动作已收尾并释放按键）",
        )

    def handback(self) -> ToolResponse:
        """人工点击“交还控制权”：递增代次、清空旧编号并强制 Agent 先重新 observe。"""
        with self._cond:
            ws_id = self._workspace_id
            if self._state != ControlState.HUMAN_CONTROL:
                return ToolResponse(
                    ok=False,
                    code=ErrorCode.INVALID_STATE,
                    state=self._state,
                    generation=self._generation,
                    message=f"当前状态 {self._state.value} 不能交还，需处于 HUMAN_CONTROL",
                )
            self._generation += 1
            self._latest_view_id = None
            self._view_consumed = False
            self._must_observe = True
            self._state = ControlState.AGENT_RUNNING
            new_gen = self._generation
            self._cond.notify_all()

        self._emit_event(
            event="handback",
            code=ErrorCode.OK,
            state=ControlState.AGENT_RUNNING,
            generation=new_gen,
            workspace_id=ws_id,
            detail="must_observe=True",
        )
        return ToolResponse(
            ok=True,
            code=ErrorCode.OK,
            state=ControlState.AGENT_RUNNING,
            generation=new_gen,
            message="已交还控制权，Agent 必须先重新 observe",
        )

    def emergency_stop(self, reason: str = "ui_stop") -> ToolResponse:
        """急停或异常退出：锁内立刻关入口、递增代次、唤醒全部等待者；锁外关闭执行器并回收进程组。"""
        with self._cond:
            ws_id = self._workspace_id
            if self._state == ControlState.STOPPED:
                return ToolResponse(
                    ok=True,
                    code=ErrorCode.STOPPED,
                    state=self._state,
                    generation=self._generation,
                    message=f"工作区已处于停止状态（原因：{self._stop_reason}）",
                )
            self._state = ControlState.STOPPED
            self._generation += 1
            self._latest_view_id = None
            self._view_consumed = False
            self._must_observe = True
            self._stop_reason = reason
            executor = self._executor
            self._executor = None
            stop_gen = self._generation
            self._cond.notify_all()

        # 锁外关闭执行器并回收受管进程组，绝不堵住控制窗或等待者
        if executor is not None:
            try:
                executor.release_all_keys()
            except Exception:
                pass
            try:
                executor.close()
            except Exception:
                pass

        cleanup_info: dict[str, Any] = {}
        if self._on_emergency_stop is not None:
            try:
                cleanup_info = self._on_emergency_stop(reason) or {}
            except Exception as exc:
                cleanup_info = {"cleanup_error": str(exc)}

        self._emit_event(
            event="emergency_stop",
            code=ErrorCode.STOPPED,
            state=ControlState.STOPPED,
            generation=stop_gen,
            workspace_id=ws_id,
            detail=f"reason={reason} cleanup={cleanup_info}",
        )
        return ToolResponse(
            ok=True,
            code=ErrorCode.STOPPED,
            state=ControlState.STOPPED,
            generation=stop_gen,
            message=f"已触发急停并回收工作区（原因：{reason}）",
            data={"stop_reason": reason, **cleanup_info},
        )
