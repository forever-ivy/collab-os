"""五态控制权仲裁器：RLock + Condition 两段锁、一次性 view_id 与代次栅栏。"""

from __future__ import annotations

import inspect
import logging
import os
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from itertools import islice
from typing import Any, TextIO

from .executor import (
    DesktopExecutor,
    DisplayUnavailableError,
    _bounded_call,
    _executor_io,
)
from .models import (
    ControlState,
    ErrorCode,
    EventRecord,
    Observation,
    ToolResponse,
    UiEvent,
    UiEventBatch,
    normalize_key,
    validate_short_text,
)

_STOP_IO_TIMEOUT = 0.35


def _accepts_keyword(fn: Callable[..., Any], name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD
        or (p.name == name and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY))
        for p in params
    )


@dataclass(frozen=True, slots=True)
class _StopContext:
    workspace_id: str
    generation: int
    reason: str
    executor: DesktopExecutor | None
    cleanup: Callable[[str], dict[str, Any] | None] | None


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
        on_handback_reset_ime: Callable[[float], tuple[bool, str]] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)

        self._max_text_len = max_text_len
        self._handoff_timeout_sec = handoff_timeout_sec
        self._driver_label = driver_label
        self._trial_label = trial_label
        self._on_emergency_stop = on_emergency_stop
        self._on_handback_reset_ime = on_handback_reset_ime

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
        self._launch_serial = 0
        self._launch_token: int | None = None
        self._launch_workspace_id: str | None = None
        self._returning = False
        self._cleanup_info: dict[str, Any] | None = {"cleanup_ok": True, "cleanup_error": "", "residual_pids": []}
        self._pending_close: DesktopExecutor | None = None
        self._cleanup_io_lock = threading.Lock()

        # 保留原始截图尺寸，迟到请求也能关联到签发时的画面。
        self._view_history: dict[str, tuple[str, int, int, int]] = {}
        self._view_history_order: deque[str] = deque(maxlen=200)

        # 每个订阅者记录下一条待取的序号，重启工作区不重置序号。
        self._ui_seq = 0
        self._ui_events: deque[UiEvent] = deque(maxlen=1024)
        self._ui_subscribers: dict[int, int] = {}
        self._next_subscription_id = 1

        # 事件日志独立锁（日志写盘绝不在仲裁器锁内执行）
        self._log_lock = threading.Lock()
        self._log_path = log_path
        self._log_dir = os.path.dirname(os.path.abspath(log_path)) if log_path else ""
        self._log_fp: TextIO | None = None
        self._log_stat: tuple[int, int] | None = None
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
        with self._cond:
            self._on_emergency_stop = cb

    def set_handback_reset_ime_callback(self, cb: Callable[[float], tuple[bool, str]] | None) -> None:
        with self._cond:
            self._on_handback_reset_ime = cb

    def subscribe_events(self, *, replay: int = 0) -> int:
        """从当前时刻订阅，可选回放缓冲区内最近的若干条事件。"""
        with self._cond:
            subscription_id = self._next_subscription_id
            self._next_subscription_id += 1
            count = min(len(self._ui_events), max(0, replay))
            self._ui_subscribers[subscription_id] = self._ui_seq + 1 - count
            return subscription_id

    def drain_events(self, subscription_id: int, *, limit: int = 128) -> UiEventBatch:
        """单独推进此订阅的游标，只报告上次读取以来因覆盖而丢失的事件。"""
        with self._cond:
            cursor = self._ui_subscribers.get(subscription_id)
            if cursor is None or cursor > self._ui_seq or limit <= 0:
                return UiEventBatch(())
            oldest = self._ui_events[0].seq
            start = max(oldest, cursor)
            end = min(self._ui_seq + 1, start + limit)
            events = tuple(islice(self._ui_events, start - oldest, end - oldest))
            self._ui_subscribers[subscription_id] = end
            return UiEventBatch(events, dropped=start - cursor)

    def unsubscribe_events(self, subscription_id: int) -> None:
        with self._cond:
            self._ui_subscribers.pop(subscription_id, None)

    def _publish_locked(
        self,
        event: str,
        action: str,
        phase: str,
        code: ErrorCode = ErrorCode.OK,
        *,
        workspace_id: str | None = None,
        **fields: Any,
    ) -> None:
        """随账本原子发布，不调用订阅者，也不等待审计锁。"""
        self._ui_seq += 1
        self._ui_events.append(
            UiEvent(
                seq=self._ui_seq,
                monotonic_ts=time.monotonic(),
                workspace_id=self._workspace_id if workspace_id is None else workspace_id,
                generation=self._generation,
                state=self._state.value,
                event=event,
                code=code.value,
                action=action,
                phase=phase,
                **fields,
            )
        )

    def _close_log_handle_locked(self) -> None:
        fp = self._log_fp
        self._log_fp = None
        self._log_stat = None
        if fp is not None:
            try:
                fp.close()
            except OSError:
                pass

    def _ensure_log_handle_locked(self) -> TextIO:
        assert self._log_path
        if self._log_fp is not None:
            if self._log_fp.closed:
                self._close_log_handle_locked()
            else:
                try:
                    st = os.stat(self._log_path)
                except OSError:
                    self._close_log_handle_locked()
                else:
                    if (st.st_dev, st.st_ino) != self._log_stat:
                        self._close_log_handle_locked()
        if self._log_fp is None:
            if self._log_dir:
                os.makedirs(self._log_dir, exist_ok=True)
            fp = open(self._log_path, "a", encoding="utf-8", buffering=1)
            try:
                st = os.fstat(fp.fileno())
            except OSError:
                try:
                    fp.close()
                except OSError:
                    pass
                raise
            self._log_fp = fp
            self._log_stat = (st.st_dev, st.st_ino)
        return self._log_fp

    def close(self) -> None:
        """关闭持久化审计日志文件句柄；若后续仍有事件，会按需重新打开。"""
        with self._log_lock:
            self._close_log_handle_locked()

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
                try:
                    fp = self._ensure_log_handle_locked()
                    fp.write(rec.to_json() + "\n")
                except OSError as exc:
                    self._close_log_handle_locked()
                    logging.getLogger(__name__).error("审计日志写入失败，已保留内存记录：%s", exc)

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
                "cleanup_ok": self._cleanup_ok,
                "cleanup_error": self._cleanup_error,
                "last_reject_reason": self._last_reject_reason,
                "screen_size": list(self._last_capture_size) if self._last_capture_size else None,
            }

    def begin_launch_token(self) -> int:
        """新启动替代旧启动，急停与挂载在同一把条件锁下消费令牌。"""
        with self._cond:
            self._launch_serial += 1
            # 清理未完成时不签发可用令牌，避免失败的启动尝试反过来阻塞清理重试。
            self._launch_token = self._launch_serial if self._cleanup_ok else None
            self._launch_workspace_id = None
            return self._launch_serial

    def cancel_launch_token(self, token: int | None = None) -> None:
        """同步撤销启动资格。即使后台回收阻塞，调用者也无需等待任何 I/O。"""
        with self._cond:
            if token is None or token == self._launch_token:
                self._launch_token = None
                self._launch_workspace_id = None

    def bind_launch_workspace(self, token: int, workspace_id: str) -> bool:
        """把本轮启动绑定到唯一工作区，供挂载前的退出通知校验。"""
        with self._cond:
            if (
                self._state != ControlState.STOPPED or self._launch_token is None
                or token != self._launch_token or not workspace_id
                or self._launch_workspace_id not in (None, workspace_id)
            ):
                return False
            self._launch_workspace_id = workspace_id
            return True

    def attach_workspace(
        self,
        workspace_id: str,
        executor: DesktopExecutor,
        *,
        display_str: str = "",
        launch_token: int | None = None,
    ) -> ToolResponse:
        """将已就绪的新工作区与执行器挂载到仲裁器，进入 IDLE 状态。"""
        with self._cond:
            if launch_token is not None and (
                launch_token != self._launch_token or self._state != ControlState.STOPPED
                or self._launch_workspace_id not in (None, workspace_id)
            ):
                return ToolResponse(False, ErrorCode.STOPPED, self._state, self._generation, "启动已取消或过期")
            if self._state != ControlState.STOPPED:
                return ToolResponse(
                    ok=False,
                    code=ErrorCode.INVALID_STATE,
                    state=self._state,
                    generation=self._generation,
                    message="已有活动工作区，请先急停后再启动新工作区",
                )
            if not self._cleanup_ok:
                return ToolResponse(
                    False, ErrorCode.BUSY, self._state, self._generation, self._cleanup_error, self._stop_data_locked()
                )
            self.cancel_launch_token()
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
            self._publish_locked("workspace_attached", "workspace", "ready")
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
            snap_ws_id = self._workspace_id
            snap_gen = self._generation
            state = self._state
            executor = self._executor

            rejection = None
            if state == ControlState.STOPPED or executor is None:
                rejection = ErrorCode.STOPPED, "工作区已停止，请重新启动工作区"
            elif state in (ControlState.HANDOFF_PENDING, ControlState.HUMAN_CONTROL):
                rejection = ErrorCode.HUMAN_IN_CONTROL, "当前处于人工接管状态，已拒绝 Agent 观察"
            elif state not in (ControlState.IDLE, ControlState.AGENT_RUNNING):
                rejection = ErrorCode.INVALID_STATE, f"当前状态 {state.value} 不允许 observe"

            if rejection is not None:
                code, message = rejection
                self._last_reject_reason = code.value
                self._publish_locked("observe_rejected", "observe", "rejected", code, message=message)

        if rejection is not None:
            self._emit_event(
                event="observe_rejected",
                code=code,
                state=state,
                generation=snap_gen,
                workspace_id=snap_ws_id,
                detail=reason,
            )
            return ToolResponse(False, code, state, snap_gen, message), None

        # 锁外截屏（绝不持锁做 X11 I/O）
        assert executor is not None
        try:
            png_bytes, width, height = executor.capture()
        except (RuntimeError, OSError, ValueError) as exc:
            code = (
                ErrorCode.DISPLAY_UNAVAILABLE
                if isinstance(exc, DisplayUnavailableError)
                else ErrorCode.INTERNAL_ERROR
            )
            with self._cond:
                cur_state = self._state
                cur_gen = self._generation
                if self._workspace_id == snap_ws_id and cur_gen == snap_gen:
                    self._last_reject_reason = code.value
                self._publish_locked(
                    "observe_failed",
                    "observe",
                    "failed",
                    code,
                    workspace_id=snap_ws_id,
                    action_generation=snap_gen,
                    message="工作区截屏失败",
                )
            self._emit_event(
                event="observe_failed",
                code=code,
                state=cur_state,
                generation=cur_gen,
                workspace_id=snap_ws_id,
                detail=str(exc),
            )
            return ToolResponse(False, code, cur_state, cur_gen, str(exc)), None

        # 截屏期间如果发生接管、急停或换工作区，丢弃过时截图。
        with self._cond:
            discarded = (
                self._workspace_id != snap_ws_id
                or self._generation != snap_gen
                or self._state not in (ControlState.IDLE, ControlState.AGENT_RUNNING)
            )
            if discarded:
                code = (
                    ErrorCode.STOPPED
                    if self._state == ControlState.STOPPED
                    else ErrorCode.HUMAN_IN_CONTROL
                    if self._state in (ControlState.HANDOFF_PENDING, ControlState.HUMAN_CONTROL)
                    else ErrorCode.STALE_GENERATION
                )
                if self._workspace_id == snap_ws_id:
                    self._last_reject_reason = code.value
                cur_ws = self._workspace_id
                message = "截屏期间控制权或工作区状态已变更，已丢弃过时截图"
                self._publish_locked(
                    "observe_discarded",
                    "observe",
                    "discarded",
                    code,
                    workspace_id=snap_ws_id,
                    action_generation=snap_gen,
                    width=width,
                    height=height,
                    message=message,
                )
            else:
                view_id = f"v-{uuid.uuid4().hex[:8]}"
                self._latest_view_id = view_id
                self._view_consumed = False
                self._must_observe = False
                self._last_capture_size = (width, height)
                self._state = ControlState.AGENT_RUNNING
                self._record_view_history_locked(view_id, snap_ws_id, snap_gen, width, height)
                self._publish_locked(
                    "observe_ok",
                    "observe",
                    "done",
                    view_id=view_id,
                    width=width,
                    height=height,
                    action_generation=snap_gen,
                    reason=reason,
                )
                self._cond.notify_all()
            final_state = self._state
            final_gen = self._generation

        if discarded:
            self._emit_event(
                event="observe_discarded",
                code=code,
                state=final_state,
                generation=final_gen,
                workspace_id=cur_ws,
                detail=f"snap_gen={snap_gen}",
            )
            return ToolResponse(False, code, final_state, final_gen, message), None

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

    def _record_view_history_locked(
        self, view_id: str, workspace_id: str, generation: int, width: int, height: int
    ) -> None:
        if len(self._view_history_order) == self._view_history_order.maxlen:
            evicted = self._view_history_order.popleft()
            self._view_history.pop(evicted, None)
        self._view_history_order.append(view_id)
        self._view_history[view_id] = (workspace_id, generation, width, height)

    def click(
        self,
        view_id: str,
        x: int,
        y: int,
        *,
        generation: int | None = None,
    ) -> ToolResponse:
        if not isinstance(x, int) or not isinstance(y, int) or isinstance(x, bool) or isinstance(y, bool):
            return self._reject_input(
                "click", view_id, generation, ErrorCode.INVALID_INPUT, "x 与 y 必须为整数像素坐标"
            )
        with self._cond:
            cap_size = self._last_capture_size
        if cap_size is not None:
            w, h = cap_size
            if x < 0 or y < 0 or x >= w or y >= h:
                return self._reject_input(
                    "click",
                    view_id,
                    generation,
                    ErrorCode.INVALID_INPUT,
                    f"坐标 ({x}, {y}) 超出当前截图边界 {w}x{h}",
                )
        elif x < 0 or y < 0:
            return self._reject_input("click", view_id, generation, ErrorCode.INVALID_INPUT, "坐标不能为负数")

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
            return self._reject_input("type_text", view_id, generation, err_code, err_msg)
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
                generation,
                ErrorCode.INVALID_INPUT,
                f"按键 {key!r} 不在安全单键白名单内（禁止组合键与危险快捷键）",
                ui_message="按键不在安全单键白名单内",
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

    def _reject_write_locked(
        self,
        op_name: str,
        view_id: str,
        generation: int | None,
        code: ErrorCode,
        msg: str,
        *,
        ui_message: str | None = None,
    ) -> ToolResponse:
        self._last_reject_reason = code.value
        view = self._view_history.get(view_id)
        self._publish_locked(
            f"{op_name}_rejected",
            op_name,
            "rejected",
            code,
            view_id=view_id,
            request_generation=generation,
            width=view[2] if view else None,
            height=view[3] if view else None,
            message=ui_message or msg,
        )
        return ToolResponse(False, code, self._state, self._generation, msg)

    def _reject_input(
        self,
        op_name: str,
        view_id: str,
        generation: int | None,
        code: ErrorCode,
        msg: str,
        *,
        ui_message: str | None = None,
    ) -> ToolResponse:
        if not isinstance(view_id, str):
            view_id = ""
        with self._cond:
            ws_id = self._workspace_id
            resp = self._reject_write_locked(op_name, view_id, generation, code, msg, ui_message=ui_message)
        self._emit_event(
            event=f"{op_name}_rejected",
            code=code,
            state=resp.state,
            generation=resp.generation,
            workspace_id=ws_id,
            view_id=view_id,
            detail=msg,
        )
        return resp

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
            return self._reject_input(op_name, "", generation, ErrorCode.INVALID_INPUT, "必须提供有效的 view_id")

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
                    reject_msg = (
                        f"view_id={view_id} 属于旧工作区或旧代次 {hist[1]}（当前 {cur_gen}），已拦截迟到动作"
                    )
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
                resp = self._reject_write_locked(op_name, view_id, generation, reject_code, reject_msg)
            else:
                # 消费、占槽及授权事件必须与接管和急停串行。
                op_id = f"{op_name}-{uuid.uuid4().hex[:6]}"
                self._view_consumed = True
                self._inflight_op_id = op_id
                op_gen = cur_gen
                op_ws = ws_id
                assert self._last_capture_size is not None
                width, height = self._last_capture_size
                op_fields = {
                    "workspace_id": op_ws,
                    "op_id": op_id,
                    "view_id": view_id,
                    "request_generation": generation,
                    "action_generation": op_gen,
                    "width": width,
                    "height": height,
                    "x": result_data.get("x"),
                    "y": result_data.get("y"),
                    "key": result_data.get("key", ""),
                    "text_length": result_data.get("length"),
                }
                self._publish_locked(f"{op_name}_authorized", op_name, "authorized", **op_fields)

        if reject_code is not None:
            self._emit_event(
                event=f"{op_name}_rejected",
                code=reject_code,
                state=cur_state,
                generation=cur_gen,
                workspace_id=ws_id,
                view_id=view_id,
                detail=f"{detail} | {reject_msg}",
            )
            return resp

        assert executor is not None
        # 授权审计与短动作均在锁外执行，写盘异常也必须释放在途槽。
        exec_error: tuple[ErrorCode, str] | None = None
        try:
            self._emit_event(
                event=f"{op_name}_authorized",
                code=ErrorCode.OK,
                state=ControlState.AGENT_RUNNING,
                generation=op_gen,
                workspace_id=op_ws,
                view_id=view_id,
                detail=f"op_id={op_id} {detail}",
            )
            runner(executor)
        except DisplayUnavailableError as exc:
            exec_error = (ErrorCode.DISPLAY_UNAVAILABLE, str(exc))
        except Exception as exc:  # noqa: BLE001 - 执行器故障统一转为工具响应
            exec_error = (ErrorCode.INTERNAL_ERROR, f"执行 {op_name} 异常: {exc}")
        finally:
            try:
                _executor_io(executor.release_all_keys, _STOP_IO_TIMEOUT)
            except Exception as exc:  # noqa: BLE001 - 任何执行器错误都必须继续清槽并唤醒等待者
                logging.getLogger(__name__).warning("动作收尾释键失败：%s", exc)
            with self._cond:
                if self._workspace_id == op_ws and self._inflight_op_id == op_id:
                    self._inflight_op_id = None
                    self._must_observe = True
                    if exec_error is not None:
                        self._last_reject_reason = exec_error[0].value
                    self._cond.notify_all()
                post_state = self._state
                post_gen = self._generation
                if exec_error is not None:
                    # 外部程序的异常可能含命令行及输入原文，只在审计中保留详情。
                    self._publish_locked(
                        f"{op_name}_failed",
                        op_name,
                        "failed",
                        exec_error[0],
                        message=f"{op_name} 执行失败",
                        **op_fields,
                    )
                else:
                    preview = actual_text if len(actual_text) <= 16 else actual_text[:15] + "…"
                    self._publish_locked(f"{op_name}_done", op_name, "done", text_preview=preview, **op_fields)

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
            follower = self._state == ControlState.HANDOFF_PENDING
            pending_gen = self._generation
            executor = self._executor
            if not follower:
                self._state = ControlState.HANDOFF_PENDING
                self._publish_locked("takeover_pending", "takeover", "pending", reason=reason)
                self._cond.notify_all()

            # 发起者等在途槽，后续请求等发起者释键并完成交接。两者都在锁外清理超时。
            stop_context = None
            while (
                self._state == ControlState.HANDOFF_PENDING
                and self._generation == pending_gen
                and (follower or self._inflight_op_id is not None)
            ):
                remain = deadline - time.monotonic()
                if remain <= 0:
                    stop_context = self._begin_stop_locked("handoff_timeout")
                    break
                self._cond.wait(timeout=remain)

            if stop_context is None:
                if follower or self._state != ControlState.HANDOFF_PENDING or self._generation != pending_gen:
                    if self._state == ControlState.HUMAN_CONTROL and self._generation == pending_gen + 1:
                        return ToolResponse(True, ErrorCode.OK, self._state, self._generation, "人工可操作")
                    timed_out = self._stop_reason == "handoff_timeout" and self._generation == pending_gen + 1
                    if timed_out:
                        # 发起者可能先超时。给并发接管者返回同一轮的回收结果。
                        self._cond.wait_for(
                            lambda: self._cleanup_info is not None or self._generation != pending_gen + 1,
                            timeout=_STOP_IO_TIMEOUT,
                        )
                    return ToolResponse(
                        ok=False,
                        code=ErrorCode.HANDOFF_TIMEOUT if timed_out else ErrorCode.STOPPED,
                        state=self._state,
                        generation=self._generation,
                        message="等待交接期间工作区已停止",
                        data=self._stop_data_locked() if timed_out and self._generation == pending_gen + 1 else {},
                    )
                self._publish_locked("takeover_pending_drained", "takeover", "drained", reason=reason)

        if stop_context is not None:
            stop_resp = self._finish_stop(stop_context)
            return ToolResponse(
                ok=False,
                code=ErrorCode.HANDOFF_TIMEOUT,
                state=stop_resp.state,
                generation=stop_resp.generation,
                message="等待交接超时，已自动触发急停回收工作区",
                data=stop_resp.data,
            )

        self._emit_event(
            event="takeover_pending_drained",
            code=ErrorCode.OK,
            state=ControlState.HANDOFF_PENDING,
            generation=pending_gen,
            workspace_id=ws_id,
            detail=reason,
        )

        return self._complete_handoff(
            ControlState.HANDOFF_PENDING, ws_id, pending_gen, executor, deadline, reason
        )

    def handback(self) -> ToolResponse:
        """释键和复核完成前保持人工态，拒绝所有智能体读写。"""
        deadline = time.monotonic() + self._handoff_timeout_sec
        with self._cond:
            if self._state != ControlState.HUMAN_CONTROL:
                return ToolResponse(
                    ok=False,
                    code=ErrorCode.INVALID_STATE,
                    state=self._state,
                    generation=self._generation,
                    message=f"当前状态 {self._state.value} 不能交还，需处于 HUMAN_CONTROL",
                )
            if self._returning:
                return ToolResponse(False, ErrorCode.BUSY, self._state, self._generation, "正在交还控制权")
            self._returning = True
            ws_id, gen, executor = self._workspace_id, self._generation, self._executor
        return self._complete_handoff(ControlState.HUMAN_CONTROL, ws_id, gen, executor, deadline)

    def _reset_handback_ime(self, ws_id: str, gen: int, deadline: float) -> str:
        """返回失败原因。释键和重置共用截止时间，严格绑定目标工作区身份且绝不在仲裁锁内运行。"""
        with self._cond:
            callback = self._on_handback_reset_ime
        if callback is None:
            return ""
        accepts_ws = _accepts_keyword(callback, "workspace_id")

        def reset() -> tuple[bool, str]:
            with self._cond:
                # 释键或调度期间可能已急停并重启，不能重置新工作区的输入法。
                if self._workspace_id != ws_id or self._generation != gen or not self._returning:
                    return False, "交还已取消"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            if accepts_ws:
                return callback(remaining, workspace_id=ws_id)
            return callback(remaining)

        try:
            ok, detail = _bounded_call(reset, deadline - time.monotonic())
            if ok is not True:
                return detail or "无法确认输入法已重置"
            return "" if time.monotonic() < deadline else "输入法重置超时"
        except TimeoutError:
            return "输入法重置超时"
        except Exception as exc:  # noqa: BLE001 - 输入法异常必须保留人工控制权
            return str(exc) or type(exc).__name__

    def _complete_handoff(
        self,
        expected: ControlState,
        ws_id: str,
        gen: int,
        executor: DesktopExecutor | None,
        deadline: float,
        reason: str = "",
    ) -> ToolResponse:
        """接管和交还共享锁外释键及锁内二次校验。过时结果不能提交，也不能急停新工作区。"""
        takeover = expected == ControlState.HANDOFF_PENDING
        target = ControlState.HUMAN_CONTROL if takeover else ControlState.AGENT_RUNNING
        event = "takeover_ready" if takeover else "handback"
        failure = None
        try:
            if executor is None:
                raise DisplayUnavailableError("工作区执行器不可用")
            _executor_io(executor.release_all_keys, deadline - time.monotonic())
        except TimeoutError:
            failure = ErrorCode.HANDOFF_TIMEOUT
        except DisplayUnavailableError:
            failure = ErrorCode.DISPLAY_UNAVAILABLE
        except Exception:  # noqa: BLE001 - 未知释键故障同样必须关闭写入口
            failure = ErrorCode.INTERNAL_ERROR

        ime_error = self._reset_handback_ime(ws_id, gen, deadline) if not takeover and failure is None else ""
        with self._cond:
            if self._state != expected or self._workspace_id != ws_id or self._generation != gen:
                code = ErrorCode.STOPPED if self._state == ControlState.STOPPED else ErrorCode.INVALID_STATE
                if self._stop_reason == "handoff_timeout" and self._generation == gen + 1:
                    code = ErrorCode.HANDOFF_TIMEOUT
                return ToolResponse(False, code, self._state, self._generation, "交接期间工作区状态已变更")
            if not ime_error and time.monotonic() >= deadline:
                failure = ErrorCode.HANDOFF_TIMEOUT
            if ime_error:
                self._returning = False
                self._last_reject_reason = ErrorCode.INTERNAL_ERROR.value
                self._publish_locked(
                    "handback_failed", "handback", "failed", ErrorCode.INTERNAL_ERROR,
                    message="输入法重置失败，仍由人工控制",
                )
                self._cond.notify_all()
            elif failure:
                timeout = failure == ErrorCode.HANDOFF_TIMEOUT
                stop = self._begin_stop_locked("handoff_timeout" if timeout else "release_failed")
            else:
                self._returning = False
                self._generation += 1
                self._latest_view_id = None
                self._view_consumed = False
                self._must_observe = True
                self._state = target
                if takeover:
                    self._publish_locked(event, "takeover", "ready", reason=reason)
                else:
                    self._publish_locked(event, "handback", "done")
                new_gen = self._generation
                self._cond.notify_all()

        if ime_error:
            self._emit_event(
                event="handback_failed", code=ErrorCode.INTERNAL_ERROR, state=expected,
                generation=gen, workspace_id=ws_id, detail=ime_error,
            )
            return ToolResponse(
                False, ErrorCode.INTERNAL_ERROR, expected, gen, f"输入法重置失败，仍由人工控制：{ime_error}"
            )
        if failure:
            stopped = self._finish_stop(stop, release_failed=True)
            message = "交接释键超时，已急停" if timeout else "无法确认按键已释放，已急停"
            return ToolResponse(False, failure, stopped.state, stopped.generation, message, stopped.data)

        self._emit_event(
            event=event,
            code=ErrorCode.OK,
            state=target,
            generation=new_gen,
            workspace_id=ws_id,
            detail=reason if takeover else "must_observe=True",
        )
        return ToolResponse(
            ok=True,
            code=ErrorCode.OK,
            state=target,
            generation=new_gen,
            message="人工可操作（在途动作已收尾并释放按键）" if takeover else "已交还控制权，Agent 必须先重新 observe",
        )

    @property
    def _cleanup_ok(self) -> bool:
        return self._cleanup_info is not None and self._cleanup_info["cleanup_ok"]

    @property
    def _cleanup_error(self) -> str:
        return "工作区仍在回收中" if self._cleanup_info is None else self._cleanup_info["cleanup_error"]

    def _stop_data_locked(self) -> dict[str, Any]:
        info = self._cleanup_info
        if info is None:
            info = {"cleanup_ok": False, "cleanup_error": self._cleanup_error, "residual_pids": []}
        return {"stop_reason": self._stop_reason, **info, "residual_pids": list(info["residual_pids"])}

    def emergency_stop(
        self, reason: str = "emergency_stop", *, workspace_id: str | None = None
    ) -> ToolResponse:
        """急停或异常退出：锁内立刻关入口、递增代次、唤醒全部等待者；锁外关闭执行器并回收进程组。"""
        with self._cond:
            if (
                workspace_id is not None
                and self._state != ControlState.STOPPED
                and workspace_id != self._workspace_id
            ):
                return ToolResponse(
                    False, ErrorCode.STALE_GENERATION, self._state, self._generation,
                    "已忽略旧工作区的退出通知",
                    {"cleanup_ok": False, "residual_pids": [], "cleanup_error": "工作区已切换"},
                )
            if self._state == ControlState.STOPPED:
                if workspace_id is None or workspace_id == self._launch_workspace_id:
                    self.cancel_launch_token()
                self._cond.notify_all()
                return ToolResponse(
                    ok=True,
                    code=ErrorCode.STOPPED,
                    state=self._state,
                    generation=self._generation,
                    message=f"工作区已处于停止状态（原因：{self._stop_reason}）",
                    data=self._stop_data_locked(),
                )
            stop_context = self._begin_stop_locked(reason)
        return self._finish_stop(stop_context)

    def _begin_stop_locked(self, reason: str) -> _StopContext:
        """只关入口并唤醒等待者，调用方必须退出最外层条件锁再清理。"""
        self._state = ControlState.STOPPED
        self.cancel_launch_token()
        self._returning = False
        self._cleanup_info = None
        self._generation += 1
        self._latest_view_id = None
        self._view_consumed = False
        self._must_observe = True
        self._stop_reason = reason
        context = _StopContext(
            self._workspace_id, self._generation, reason, self._executor, self._on_emergency_stop
        )
        self._executor = None
        self._publish_locked("stop_requested", "stop", "pending", ErrorCode.STOPPED, reason=reason)
        self._cond.notify_all()
        return context

    def retry_cleanup(self, timeout_sec: float = 5.0) -> ToolResponse:
        """只允许重试已停止的工作区，保留最初的急停原因与代次。"""
        with self._cond:
            if self._state != ControlState.STOPPED:
                return ToolResponse(False, ErrorCode.INVALID_STATE, self._state, self._generation, "工作区仍在运行")
            if self._cleanup_info is None or self._launch_token is not None:
                return ToolResponse(
                    False, ErrorCode.BUSY, self._state, self._generation, "正在回收或启动工作区", self._stop_data_locked()
                )
            context = _StopContext(
                self._workspace_id, self._generation, self._stop_reason, self._pending_close, self._on_emergency_stop
            )
            self._cleanup_info = None
        return self._finish_stop(context, retry_timeout=timeout_sec)

    def _run_cleanup(
        self, cleanup: Callable[..., dict[str, Any] | None], reason: str, force: bool, deadline: float
    ) -> dict[str, Any]:
        # 超时的旧版回调可能仍在运行。不得与它并行回收或提前报告可重启。
        if not self._cleanup_io_lock.acquire(blocking=False):
            raise RuntimeError("上次工作区回收尚未结束")
        try:
            parameters = inspect.signature(cleanup).parameters
            kwargs: dict[str, Any] = {}
            if force and "force_xephyr" in parameters:
                kwargs["force_xephyr"] = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("工作区回收超时")
            if "timeout_sec" in parameters:
                kwargs["timeout_sec"] = remaining
            return dict(cleanup(reason, **kwargs) or {})
        finally:
            self._cleanup_io_lock.release()

    def _finish_stop(
        self, stop_context: _StopContext, *, release_failed: bool = False, retry_timeout: float | None = None
    ) -> ToolResponse:
        """强回收前的释键或关闭故障只记入审计，最终关闭与进程回收都成功才能重新挂载。"""
        executor = stop_context.executor
        reason = stop_context.reason
        ws_id = stop_context.workspace_id
        stop_gen = stop_context.generation
        retry = retry_timeout is not None
        event = "retry_cleanup" if retry else "emergency_stop"
        # 首次回收的五个进程组各有两段 1.5s 退出等待。重试共用调用方的总预算。
        deadline = time.monotonic() + (retry_timeout if retry_timeout is not None else 20.0)
        errors: list[str] = []
        release_warning = ""

        force = not retry and (release_failed or reason == "handoff_timeout")
        if force:
            release_warning = "交接超时，未确认释键" if reason == "handoff_timeout" else "交接释键失败"
        if executor is not None and not retry and not force:
            stage = "释键"
            try:
                if reason != "xephyr_exited":
                    _executor_io(executor.release_all_keys, _STOP_IO_TIMEOUT)
                stage = "关闭执行器"
                _executor_io(executor.close, _STOP_IO_TIMEOUT)
                executor = None
            except Exception as exc:  # noqa: BLE001 - 先回收 Xephyr，唤醒阻塞的 Xlib
                release_warning = f"{stage}失败：{str(exc) or type(exc).__name__}"
                force = True

        cleanup_info: dict[str, Any] = {}
        cleanup = stop_context.cleanup
        if cleanup is not None:
            try:
                cleanup_info = _bounded_call(
                    lambda: self._run_cleanup(cleanup, event if retry else reason, force, deadline),
                    deadline - time.monotonic(),
                )
            except TimeoutError:
                errors.append("工作区回收超时")
            except Exception as exc:  # noqa: BLE001 - 对外回报清理失败，包括外部回调的异常
                errors.append(str(exc) or type(exc).__name__)
        if executor is not None:
            try:
                _executor_io(executor.close, min(_STOP_IO_TIMEOUT, deadline - time.monotonic()))
                executor = None
            except Exception as exc:  # noqa: BLE001 - 保留执行器，下次重试必须真正关闭
                errors.append(f"关闭执行器失败：{str(exc) or type(exc).__name__}")

        reported = cleanup_info.get("residual_pids", [])
        if isinstance(reported, (list, tuple)) and all(type(pid) is int for pid in reported):
            residual = list(reported)
        else:
            residual = []
            errors.append("清理回调返回了无效的残留进程列表")
        stop_error = cleanup_info.get("cleanup_error") or cleanup_info.get("stop_error")
        if stop_error:
            errors.append(str(stop_error))
        if residual and not stop_error:
            errors.append(f"残留受管进程: {residual}")
        if cleanup_info.get("cleanup_ok") is False and not errors:
            errors.append("工作区回收未完成")
        cleanup_info.update(cleanup_ok=not errors, residual_pids=residual, cleanup_error="；".join(errors))

        code = ErrorCode.STOPPED
        if retry:
            code = ErrorCode.INTERNAL_ERROR if errors else ErrorCode.OK
        with self._cond:
            if self._generation == stop_gen:
                self._cleanup_info = cleanup_info
                self._pending_close = executor
            self._publish_locked(
                event, "stop", "failed" if errors else "done", code, workspace_id=ws_id, reason=reason
            )
            self._cond.notify_all()
        detail = f"reason={reason} cleanup={cleanup_info}"
        if release_warning:
            detail += f" release_warning={release_warning}"
        self._emit_event(
            event=event, code=code, state=ControlState.STOPPED, generation=stop_gen,
            workspace_id=ws_id, detail=detail,
        )
        if retry:
            message = cleanup_info["cleanup_error"] or "工作区回收完成"
        else:
            message = "已急停，工作区清理未完成" if errors else f"已触发急停并回收工作区（原因：{reason}）"
        return ToolResponse(
            ok=not retry or not errors,
            code=code,
            state=ControlState.STOPPED,
            generation=stop_gen,
            message=message,
            data={"stop_reason": reason, **cleanup_info, "residual_pids": list(residual)},
        )
