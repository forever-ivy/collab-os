"""One GUI-thread reader, separate control, emergency and process-scan workers."""

from __future__ import annotations

import inspect
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Protocol

from PySide6.QtCore import QObject, QTimer, Signal

from collab_os.executor import GuardedX11Executor
from collab_os.models import ControlState as State

from .theme import TAKEOVER_STATES

MAX_CLEANUP_RETRIES = 2


def _exited(handle):
    marker = getattr(handle, "exited", None)
    return marker is not None and marker.is_set()


class UiEventLike(Protocol):
    seq: int
    monotonic_ts: float
    workspace_id: str
    generation: int
    state: str
    event: str
    code: str
    action: str
    phase: str
    op_id: str
    view_id: str
    x: int | None
    y: int | None
    width: int | None
    height: int | None
    text_preview: str
    text_length: int | None
    key: str
    request_generation: int | None
    action_generation: int | None
    reason: str
    message: str


class UiEventBatchLike(Protocol):
    events: tuple[UiEventLike, ...]
    dropped: int


class UiController(QObject):
    snapshotChanged = Signal(object)
    eventsReceived = Signal(object)
    processesChanged = Signal(object)
    workspaceStarted = Signal(object)
    operationFailed = Signal(str, str)
    cleanupFinished = Signal(object)
    shutdownReady = Signal()

    def __init__(self, *, config, workspace_manager, arbiter, parent=None):
        super().__init__(parent)
        self.config = config
        self.wm = workspace_manager
        self.arbiter = arbiter
        self.subscription = arbiter.subscribe_events(replay=128)
        self._control = ThreadPoolExecutor(1, thread_name_prefix="workspace")
        self._emergency = ThreadPoolExecutor(1, thread_name_prefix="emergency")
        self._scanner = ThreadPoolExecutor(1, thread_name_prefix="processes")
        self._tasks: dict[str, tuple[int, str, Future]] = {}
        self._cancel = threading.Event()
        self.launch_epoch = 0
        self.closing = self.closed = False
        self.cleanup_error = ""
        self._retries = 0
        self._last = None
        self._ready = False
        # Futures are collected by the GUI thread. Workers never call a Qt object,
        # post a callback or need a running Qt event loop to finish cleanup.
        self.poll = QTimer(self, interval=25)
        self.poll.timeout.connect(self._tick)
        self.poll.start()
        self.refresh = QTimer(self, interval=50)
        self.refresh.timeout.connect(self.publish)
        self.refresh.start()
        self.scan = QTimer(self, interval=500)
        self.scan.timeout.connect(self._read_processes)

    @property
    def starting(self):
        return "start" in self._tasks

    @property
    def stopping(self):
        return "stop" in self._tasks

    @property
    def takeover_requested(self):
        return "takeover" in self._tasks

    @property
    def returning(self):
        return "handback" in self._tasks

    def can_start(self, snapshot):
        return (
            not self.closing
            and not self.cleanup_error
            and snapshot["state"] == State.STOPPED
            and not self._tasks.keys() - {"scan"}
            and self.wm.handle is None
            and not getattr(self.wm, "last_residual_pids", [])
        )

    def publish(self, *, force=False):
        if self.closing:
            return
        snapshot = self.arbiter.snapshot()
        ready = self.can_start(snapshot)
        if force or snapshot != self._last or ready != self._ready:
            self._last, self._ready = snapshot, ready
            self.snapshotChanged.emit(snapshot)

    def _submit(self, name, pool, function, *args):
        workspace = "" if name == "stop" else self.arbiter.snapshot()["workspace_id"]
        self._tasks[name] = self.launch_epoch, workspace, pool.submit(function, *args)
        if name != "scan":
            self.publish(force=True)

    def start(self, *, preset: str, parent_xid: int) -> None:
        if not self.can_start(self.arbiter.snapshot()):
            return
        if type(parent_xid) is not int or not 0 < parent_xid <= 0xFFFFFFFF:
            raise ValueError("无效的 X11 嵌入父窗口 XID")
        # Reserve before the worker can be queued. Stop invalidates the token
        # under the very same lock that commits attach_workspace.
        begin = getattr(self.arbiter, "begin_launch_token", None)
        token = begin() if begin else None
        self.launch_epoch += 1
        self._cancel = threading.Event()
        self._submit("start", self._control, self._launch, preset, parent_xid, self._cancel, token)

    def _launch(self, preset, parent_xid, cancel, token):
        if cancel.is_set():
            return None
        handle = self.wm.start_workspace(
            app_preset=preset, app_url=self.config.app_url, parent_xid=parent_xid
        )
        executor = None
        attached = False
        try:
            if _exited(handle):
                raise RuntimeError("Xephyr 在工作区挂载前已退出")
            if cancel.is_set():
                return None
            executor = GuardedX11Executor(handle.display_str, handle.xauth_path)
            attach = self.arbiter.attach_workspace
            kwargs = {"display_str": handle.display_str}
            # Do not retry a TypeError from *inside* attach: it may have committed.
            parameters = inspect.signature(attach).parameters
            if "launch_token" in parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()
            ):
                kwargs["launch_token"] = token
            if cancel.is_set():
                return None
            if _exited(handle):
                raise RuntimeError("Xephyr 在工作区挂载前已退出")
            response = attach(handle.workspace_id, executor, **kwargs)
            if not response.ok:
                raise RuntimeError(getattr(response, "message", "") or "工作区挂载被拒绝")
            attached = True
            if _exited(handle):
                self.arbiter.emergency_stop("xephyr_exited")
                raise RuntimeError("Xephyr 在工作区挂载时已退出")
            if cancel.is_set():
                self.arbiter.emergency_stop("launch_cancelled")
                return None
            return handle
        finally:
            if not attached:
                # An attach may commit before its audit write raises.
                snapshot = self.arbiter.snapshot()
                if snapshot["workspace_id"] == handle.workspace_id and snapshot["state"] != State.STOPPED:
                    self.arbiter.emergency_stop("attach_failed")
                else:
                    try:
                        if executor is not None:
                            executor.close()
                    finally:
                        self.wm.stop_all(reason="launch_cancelled" if cancel.is_set() else "attach_failed")

    def takeover(self, reason: str = "ui_button") -> None:
        if (
            self.closing
            or self.starting
            or self.stopping
            or self.takeover_requested
            or self.returning
            or self.arbiter.snapshot()["state"] not in TAKEOVER_STATES
        ):
            return
        self._submit("takeover", self._control, self.arbiter.request_takeover, reason)

    def handback(self) -> None:
        if (
            self.closing
            or self.stopping
            or self.returning
            or self.arbiter.snapshot()["state"] != State.HUMAN_CONTROL
        ):
            return
        self._submit("handback", self._control, self.arbiter.handback)

    def emergency_stop(self, reason: str = "ui_stop") -> None:
        if self.closed or self.stopping:
            return
        self.launch_epoch += 1
        self._cancel.set()
        self._retries = 0
        self._stop_reason = reason
        self.cleanup_error = ""
        launch = self._tasks.get("start")
        self._submit("stop", self._emergency, self._stop, reason, launch[-1] if launch else None)

    def _stop(self, reason, launch):
        # Never queue behind a pending takeover, a launch, or a slow /proc scan.
        try:
            result = self.arbiter.emergency_stop(reason)
        finally:
            if launch:
                # The initial STOPPED response can predate a late attach.
                launch.exception()
                if self.arbiter.snapshot()["state"] != State.STOPPED:
                    result = self.arbiter.emergency_stop(reason)
        return result

    def _retry_cleanup(self):
        # Once STOPPED, emergency_stop can be a no-op. Retry the outstanding
        # process cleanup directly, without another launch or control worker.
        if self.arbiter.snapshot()["state"] == State.STOPPED and (
            self.wm.handle is not None or getattr(self.wm, "last_residual_pids", [])
        ):
            return self.wm.stop_all(reason=self._stop_reason)
        return self.arbiter.emergency_stop(self._stop_reason)

    def _check_cleanup(self, future):
        error = future.exception()
        result = None if error else future.result()
        data = result if isinstance(result, dict) else getattr(result, "data", None) or {}
        problems = []
        if error:
            problems.append(str(error) or type(error).__name__)
        elif not getattr(result, "ok", True) or not data.get("cleanup_ok", True) or data.get("cleanup_error"):
            problems.append(str(data.get("cleanup_error") or getattr(result, "message", "") or "清理未完成"))
        if self.arbiter.snapshot()["state"] != State.STOPPED or self.wm.handle is not None:
            problems.append("工作区仍在运行")
        residual = getattr(self.wm, "last_residual_pids", []) or data.get("residual_pids", [])
        if residual:
            problems.append(f"残留 PID {', '.join(map(str, residual))}")
        if not problems:
            self.cleanup_error = ""
            self.cleanupFinished.emit(result)
            return
        self.cleanup_error = "工作区清理失败 · " + " · ".join(problems)
        if self._retries < MAX_CLEANUP_RETRIES:
            self._retries += 1
            self.operationFailed.emit(
                "stop", f"{self.cleanup_error}，正在重试（{self._retries}/{MAX_CLEANUP_RETRIES}）"
            )
            self._submit("stop", self._emergency, self._retry_cleanup)
        else:
            self.operationFailed.emit("stop", self.cleanup_error)

    def set_inspecting(self, expanded):
        if expanded and not self.closing:
            self.scan.start()
            self._read_processes()
        else:
            self.scan.stop()

    def _read_processes(self):
        if self.scan.isActive() and "scan" not in self._tasks:
            self._submit("scan", self._scanner, self.wm.process_tree)

    def _collect(self, name, epoch, workspace, future):
        del self._tasks[name]
        snapshot = self.arbiter.snapshot()
        current = epoch == self.launch_epoch and (name == "start" or workspace == snapshot["workspace_id"])
        error = future.exception()
        if name == "stop":
            self._check_cleanup(future)
        elif error is not None:
            if current:
                self.operationFailed.emit(name, str(error))
                if name == "start" and (
                    self.wm.handle is not None or getattr(self.wm, "last_residual_pids", [])
                ):
                    self.emergency_stop("startup_failed")
        elif current and not self.closing:
            result = future.result()
            if name == "start":
                if result and _exited(result):
                    self.operationFailed.emit(name, "Xephyr 在工作区启动时已退出")
                    self.emergency_stop("xephyr_exited")
                elif (
                    result
                    and result.workspace_id == snapshot["workspace_id"]
                    and snapshot["state"] != State.STOPPED
                ):
                    self.workspaceStarted.emit(result)
            elif name == "scan":
                if self.scan.isActive():
                    self.processesChanged.emit(result)
            elif not result.ok:
                self.operationFailed.emit(name, result.message)
        if name != "scan":
            self.publish(force=True)

    def _tick(self):
        for name, (epoch, workspace, future) in list(self._tasks.items()):
            if future.done():
                self._collect(name, epoch, workspace, future)
        if self.closing:
            if not self._tasks:
                self._finish()
            return
        batch: UiEventBatchLike = self.arbiter.drain_events(self.subscription, limit=128)
        if batch.events or batch.dropped:
            self.publish()
            self.eventsReceived.emit(batch)

    def shutdown(self) -> None:
        if self.closing:
            return
        self.closing = True
        self.refresh.stop()
        self.scan.stop()
        self.emergency_stop("window_closed")

    def _finish(self):
        if self.closed:
            return
        self.closed = True
        self.poll.stop()
        self.arbiter.unsubscribe_events(self.subscription)
        for pool in (self._control, self._emergency, self._scanner):
            pool.shutdown(wait=True)
        self.shutdownReady.emit()

    def finish_before_quit(self):
        """Last resort if Qt is already leaving the event loop."""
        if not self.closed:
            self.shutdown()
            while not self.closed:
                for _, _, future in self._tasks.values():
                    future.exception()
                self._tick()
