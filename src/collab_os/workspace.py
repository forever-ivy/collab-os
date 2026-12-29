"""Linux Xephyr 虚拟工作区进程生命周期与环境隔离管理。"""

from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable

from .models import ProcessRecord, WorkspaceConfig


class WorkspaceError(RuntimeError):
    """工作区启动或环境准备失败。"""


@dataclass
class _ManagedProc:
    role: str
    proc: subprocess.Popen[bytes]
    pgid: int
    cmd_summary: str


@dataclass
class WorkspaceHandle:
    """已就绪工作区的只读句柄。"""

    workspace_id: str
    display_num: int
    display_str: str
    xauth_path: str
    runtime_dir: str
    app_preset: str
    screen_width: int
    screen_height: int
    parent_xid: int | None = None


def _system_process_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """仅在外部程序的环境副本中撤销 PyInstaller 注入，保留执行器的最小环境。"""
    env = os.environ.copy() if base is None else base.copy()
    if getattr(sys, "frozen", False) or hasattr(sys, "_MEIPASS") or "LD_LIBRARY_PATH_ORIG" in os.environ:
        original = os.environ.get("LD_LIBRARY_PATH_ORIG")
        if original:
            env["LD_LIBRARY_PATH"] = original
        else:
            env.pop("LD_LIBRARY_PATH", None)
        env.pop("LD_LIBRARY_PATH_ORIG", None)
        env.pop("QT_PLUGIN_PATH", None)
        env.pop("QT_QPA_PLATFORM_PLUGIN_PATH", None)
    return env


def _pids_in_pgid(pgid: int) -> list[int]:
    """扫描 /proc 获取仍属于指定 PGID 的活进程 PID（仅 Linux 有效）。"""
    if pgid <= 0 or not os.path.isdir("/proc"):
        return []
    found: list[int] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="ignore") as fp:
                stat_text = fp.read()
            rparen = stat_text.rfind(")")
            if rparen < 0:
                continue
            fields = stat_text[rparen + 2 :].split()
            # fields[0]=state, fields[1]=ppid, fields[2]=pgrp
            if len(fields) >= 3 and fields[0] != "Z" and int(fields[2]) == pgid:
                found.append(pid)
        except (OSError, ValueError):
            continue
    return found


def _read_ppid(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="ignore") as fp:
            stat_text = fp.read()
        rparen = stat_text.rfind(")")
        if rparen >= 0:
            fields = stat_text[rparen + 2 :].split()
            if len(fields) >= 2:
                return int(fields[1])
    except (OSError, ValueError):
        pass
    return os.getpid()


def find_free_display(start: int = 99, max_tries: int = 50) -> int:
    """选择未被占用的 X11 显示号。"""
    for num in range(start, start + max_tries):
        sock = f"/tmp/.X11-unix/X{num}"
        lock = f"/tmp/.X{num}-lock"
        if not os.path.exists(sock) and not os.path.exists(lock):
            return num
    raise WorkspaceError(f"在 :{start}..:{start + max_tries - 1} 范围内未找到空闲 X11 显示号")


class WorkspaceManager:
    """管理 Xephyr、Openbox 与目标应用的独立进程组启动、监视与逆序回收。"""

    def __init__(
        self,
        config: WorkspaceConfig | None = None,
        on_xephyr_exit: Callable[[str], None] | None = None,
        host_display: str | None = None,
        host_xauthority: str | None = None,
    ) -> None:
        self.config = config or WorkspaceConfig()
        self._on_xephyr_exit = on_xephyr_exit
        self._host_display = host_display
        self._host_xauthority = host_xauthority

        self._op_lock = threading.Lock()
        self._stopping = threading.Event()
        self._handle: WorkspaceHandle | None = None
        self._managed: list[_ManagedProc] = []
        self._log_files: list[object] = []
        self._watchdog_thread: threading.Thread | None = None
        self._last_residual_pids: list[int] = []
        self._last_exit_statuses: dict[str, int | None] = {}

    @property
    def handle(self) -> WorkspaceHandle | None:
        return self._handle

    @property
    def last_residual_pids(self) -> list[int]:
        return list(self._last_residual_pids)

    @property
    def last_exit_statuses(self) -> dict[str, int | None]:
        return dict(self._last_exit_statuses)

    def _resolve_host_env(self) -> dict[str, str]:
        env = _system_process_env()
        disp = self._host_display or env.get("DISPLAY")
        if not disp:
            raise WorkspaceError("未检测到主桌面 DISPLAY 环境变量，请在 Ubuntu Xorg 图形会话中运行")
        env["DISPLAY"] = disp
        if self._host_xauthority:
            env["XAUTHORITY"] = self._host_xauthority
        return env

    def _build_workspace_env(self, display_str: str, xauth_path: str, runtime_dir: str) -> dict[str, str]:
        env = _system_process_env()
        env["DISPLAY"] = display_str
        env["XAUTHORITY"] = xauth_path
        env["XDG_RUNTIME_DIR"] = runtime_dir
        env.setdefault("LANG", "C.UTF-8")
        env.setdefault("LC_ALL", "C.UTF-8")
        # 清空宿主 D-Bus 与会话管理器地址，避免受管应用复用主桌面单实例
        env.pop("DBUS_SESSION_BUS_ADDRESS", None)
        env.pop("SESSION_MANAGER", None)
        env.pop("DESKTOP_STARTUP_ID", None)
        return env

    def _create_xauth(self, display_str: str, xauth_path: str) -> None:
        xauth_bin = shutil.which("xauth")
        if not xauth_bin:
            raise WorkspaceError("未找到 xauth 命令，请先安装 xauth")
        cookie = secrets.token_hex(16)
        res = subprocess.run(
            [xauth_bin, "-f", xauth_path, "add", display_str, ".", cookie],
            env=_system_process_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise WorkspaceError(f"生成临时 XAUTHORITY 失败: {res.stderr.strip()}")
        os.chmod(xauth_path, 0o600)

    def _wait_xephyr_ready(
        self,
        proc: subprocess.Popen[bytes],
        display_num: int,
        ws_env: dict[str, str],
        timeout_sec: float,
    ) -> tuple[int, int] | None:
        sock = f"/tmp/.X11-unix/X{display_num}"
        xdpyinfo = shutil.which("xdpyinfo")
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise WorkspaceError(f"Xephyr 启动后提前退出（退出码 {proc.returncode}）")
            if os.path.exists(sock):
                if xdpyinfo:
                    probe = subprocess.run(
                        [xdpyinfo, "-display", f":{display_num}"],
                        env=ws_env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        errors="replace",
                        timeout=2,
                        check=False,
                    )
                    if probe.returncode == 0:
                        # 使用工作区自己的显示与认证，读取第一个屏幕的实际根窗口尺寸。
                        match = re.search(r"dimensions:\s+([1-9]\d*)x([1-9]\d*)\s+pixels", probe.stdout)
                        if match:
                            return int(match[1]), int(match[2])
                        return None
                else:
                    return None
            time.sleep(0.1)
        raise WorkspaceError(f"等待 Xephyr :{display_num} 就绪超时（{timeout_sec:.1f}s）")

    def _spawn(
        self,
        role: str,
        cmd: list[str],
        env: dict[str, str],
        log_dir: str,
    ) -> _ManagedProc:
        log_path = os.path.join(log_dir, f"{role}.log")
        log_fp = open(log_path, "wb")
        self._log_files.append(log_fp)
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        mp = _ManagedProc(
            role=role,
            proc=proc,
            pgid=proc.pid,  # start_new_session=True 保证新会话与进程组 ID 等于子进程 PID
            cmd_summary=" ".join(cmd),
        )
        self._managed.append(mp)
        return mp

    @staticmethod
    def _wait_socket(mp: _ManagedProc, path: str) -> bool:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and mp.proc.poll() is None:
            if os.path.exists(path):
                return True
            time.sleep(0.02)
        return False

    def _prepare_ibus(self, env: dict[str, str], runtime_dir: str) -> None:
        """为嵌入应用准备独立会话。没有私有总线时绝不启动或替换宿主输入法。"""
        for name in (
            "IBUS_ADDRESS",
            "IBUS_ADDRESS_FILE",
            "DBUS_STARTER_ADDRESS",
            "DBUS_STARTER_BUS_TYPE",
            "DBUS_SESSION_BUS_PID",
            "DBUS_SESSION_BUS_WINDOWID",
            "WAYLAND_DISPLAY",
            "WAYLAND_SOCKET",
        ):
            env.pop(name, None)
        env.update(
            GTK_IM_MODULE="ibus",
            QT_IM_MODULE="ibus",
            XMODIFIERS="@im=ibus",
            XDG_CONFIG_HOME=os.path.join(runtime_dir, "config"),
        )
        ibus_bin = shutil.which("ibus-daemon")
        dbus_bin = shutil.which("dbus-daemon")
        if not ibus_bin or not dbus_bin:
            return

        bus_path = os.path.join(runtime_dir, "bus")
        bus_address = f"unix:path={bus_path}"
        ibus_path = os.path.join(runtime_dir, "ibus.sock")
        ibus_address = f"unix:path={ibus_path}"
        try:
            # 两个守护进程均以前台模式受管，不能 daemonize 或 --replace。
            bus = self._spawn(
                role="dbus",
                cmd=[dbus_bin, "--session", "--nofork", "--nopidfile", f"--address={bus_address}"],
                env=env.copy(),
                log_dir=runtime_dir,
            )
            if not self._wait_socket(bus, bus_path):
                return
            env["DBUS_SESSION_BUS_ADDRESS"] = bus_address
            env["IBUS_ADDRESS"] = ibus_address
            ibus = self._spawn(
                role="ibus",
                cmd=[ibus_bin, "--xim", f"--address={ibus_address}"],
                env=env.copy(),
                log_dir=runtime_dir,
            )
            if not self._wait_socket(ibus, ibus_path):
                return
            cli = shutil.which("ibus")
            if cli:
                engines = subprocess.run(
                    [cli, "list-engine"],
                    env=env,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=2,
                    check=False,
                )
                if engines.returncode != 0 or "libpinyin" not in engines.stdout:
                    logging.getLogger(__name__).info("工作区未检测到 IBus libpinyin 引擎")
        except (OSError, subprocess.SubprocessError) as exc:
            logging.getLogger(__name__).info("工作区 IBus 初始化未完成：%s", exc)

    def _build_app_command(
        self, app_preset: str, runtime_dir: str, app_url: str | None, *, has_session: bool = False
    ) -> list[str]:
        dbus_run = None if has_session else shutil.which("dbus-run-session")
        prefix = [dbus_run, "--"] if dbus_run else []

        if app_preset == "mousepad":
            mp_bin = shutil.which("mousepad")
            if not mp_bin:
                raise WorkspaceError("未找到 mousepad，请先安装 mousepad")
            cmd = prefix + [mp_bin, "--disable-server"]
            if self.config.mousepad_file:
                cmd.append(self.config.mousepad_file)
            return cmd

        if app_preset == "firefox":
            ff_bin = shutil.which("firefox")
            if not ff_bin:
                raise WorkspaceError("未找到 firefox 浏览器")
            profile_dir = os.path.join(runtime_dir, "firefox_profile")
            os.makedirs(profile_dir, mode=0o700, exist_ok=True)
            url = app_url or self.config.app_url
            return prefix + [ff_bin, "--no-remote", "--profile", profile_dir, url]

        raise WorkspaceError(f"不支持的应用预设: {app_preset}")

    def start_workspace(
        self,
        app_preset: str | None = None,
        app_url: str | None = None,
        *,
        parent_xid: int | None = None,
    ) -> WorkspaceHandle:
        """按 Xephyr → Openbox → 目标应用 顺序启动独立工作区，失败自动逆序清理。"""
        if parent_xid is not None and (
            isinstance(parent_xid, bool) or not isinstance(parent_xid, int) or not 0 < parent_xid <= 0xFFFFFFFF
        ):
            raise WorkspaceError("无效的 X11 嵌入父窗口 XID")
        with self._op_lock:
            if self._handle is not None:
                raise WorkspaceError("已有运行中的工作区，请先停止后再启动")

            xephyr_bin = shutil.which("Xephyr")
            openbox_bin = shutil.which("openbox")
            if not xephyr_bin:
                raise WorkspaceError("未找到 Xephyr，请安装 xserver-xephyr")
            if not openbox_bin:
                raise WorkspaceError("未找到 openbox，请安装 openbox")

            self._stopping.clear()
            self._managed.clear()
            self._log_files.clear()
            self._last_residual_pids = []
            self._last_exit_statuses = {}

            preset = app_preset or self.config.app_preset
            workspace_id = f"ws-{uuid.uuid4().hex[:8]}"
            display_num = find_free_display(self.config.display_start)
            display_str = f":{display_num}"
            runtime_dir = tempfile.mkdtemp(prefix=f"collab_os_{workspace_id}_")
            os.chmod(runtime_dir, 0o700)
            xauth_path = os.path.join(runtime_dir, "Xauthority")

            try:
                host_env = self._resolve_host_env()
                self._create_xauth(display_str, xauth_path)
                ws_env = self._build_workspace_env(display_str, xauth_path, runtime_dir)

                # 1. 启动 Xephyr（注意：Xephyr -title 仅支持 Latin-1，固定使用 ASCII 标题）
                screen_spec = f"{self.config.screen_width}x{self.config.screen_height}"
                xephyr_cmd = [xephyr_bin, display_str, "-auth", xauth_path]
                if parent_xid is not None:
                    # Xephyr 要求 -parent 位于对应的 -screen 前，否则可能再创建一块屏幕。
                    xephyr_cmd.extend(["-parent", str(parent_xid)])
                xephyr_cmd.extend(["-screen", screen_spec])
                if parent_xid is not None:
                    xephyr_cmd.extend(["-resizeable", "-no-host-grab"])
                xephyr_cmd.extend(["-title", f"Xephyr {display_str} Workspace"])
                xephyr_mp = self._spawn(
                    role="xephyr",
                    cmd=xephyr_cmd,
                    env=host_env,
                    log_dir=runtime_dir,
                )
                detected_size = self._wait_xephyr_ready(
                    xephyr_mp.proc,
                    display_num,
                    ws_env,
                    timeout_sec=self.config.startup_timeout_sec,
                )
                screen_size = (self.config.screen_width, self.config.screen_height)
                if parent_xid is not None:
                    screen_size = detected_size or screen_size
                    self._prepare_ibus(ws_env, runtime_dir)

                # 2. 启动 Openbox 窗口管理器
                ob_mp = self._spawn(
                    role="openbox",
                    cmd=[openbox_bin],
                    env=ws_env,
                    log_dir=runtime_dir,
                )
                time.sleep(0.5)
                if ob_mp.proc.poll() is not None:
                    raise WorkspaceError(f"Openbox 启动后提前退出（退出码 {ob_mp.proc.returncode}）")

                # 3. 启动隔离目标应用（Mousepad 或 Firefox）
                app_cmd = self._build_app_command(
                    preset, runtime_dir, app_url, has_session="DBUS_SESSION_BUS_ADDRESS" in ws_env
                )
                app_mp = self._spawn(
                    role=preset,
                    cmd=app_cmd,
                    env=ws_env,
                    log_dir=runtime_dir,
                )
                self._wait_app_window(app_mp.proc, ws_env, preset, timeout_sec=6.0, screen_size=screen_size)

                handle = WorkspaceHandle(
                    workspace_id=workspace_id,
                    display_num=display_num,
                    display_str=display_str,
                    xauth_path=xauth_path,
                    runtime_dir=runtime_dir,
                    app_preset=preset,
                    screen_width=screen_size[0],
                    screen_height=screen_size[1],
                    parent_xid=parent_xid,
                )
                self._handle = handle

                # 启动 Xephyr 关窗/崩溃监视线程
                self._watchdog_thread = threading.Thread(
                    target=self._watch_xephyr,
                    args=(xephyr_mp.proc, workspace_id),
                    name=f"xephyr-watchdog-{workspace_id}",
                    daemon=True,
                )
                self._watchdog_thread.start()
                return handle

            except Exception:
                self._stop_all_locked(runtime_dir=runtime_dir, display_num=display_num, reason="startup_failed")
                raise

    def _wait_app_window(
        self,
        proc: subprocess.Popen[bytes],
        ws_env: dict[str, str],
        preset: str,
        timeout_sec: float,
        screen_size: tuple[int, int],
    ) -> None:
        xdotool = shutil.which("xdotool")
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise WorkspaceError(f"目标应用 {preset} 启动后提前退出（退出码 {proc.returncode}）")
            if xdotool:
                # IBus 面板也可能有可见窗口，不能把候选窗误当作目标应用。
                match = ["--class", preset] if "DBUS_SESSION_BUS_ADDRESS" in ws_env else ["--name", "."]
                res = subprocess.run(
                    [xdotool, "search", "--onlyvisible", *match],
                    env=ws_env,
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                )
                win_ids = [w.strip() for w in res.stdout.splitlines() if w.strip()]
                if win_ids:
                    # 激活并将任务应用铺满虚拟桌面，避免黑边与漂移坐标导致误点菜单栏
                    target_win = win_ids[-1]
                    subprocess.run(
                        [
                            xdotool,
                            "windowmove",
                            "--sync",
                            target_win,
                            "0",
                            "0",
                            "windowsize",
                            "--sync",
                            target_win,
                            str(screen_size[0]),
                            str(screen_size[1]),
                            "windowactivate",
                            "--sync",
                            target_win,
                        ],
                        env=ws_env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=3,
                        check=False,
                    )
                    time.sleep(0.35)
                    return
            time.sleep(0.2)
        # Firefox 首次冷启动可能稍慢，只要进程存活不阻断启动

    def _watch_xephyr(self, xephyr_proc: subprocess.Popen[bytes], workspace_id: str) -> None:
        xephyr_proc.wait()
        if self._stopping.is_set():
            return
        if self._handle is not None and self._handle.workspace_id == workspace_id:
            if self._on_xephyr_exit is not None:
                self._on_xephyr_exit("xephyr_exited")

    def stop_all(self, reason: str = "stop") -> dict[str, object]:
        """幂等、逆序回收所有受管进程组，并删除临时认证与运行目录。"""
        with self._op_lock:
            runtime_dir = self._handle.runtime_dir if self._handle else None
            display_num = self._handle.display_num if self._handle else None
            return self._stop_all_locked(runtime_dir=runtime_dir, display_num=display_num, reason=reason)

    def _stop_all_locked(
        self,
        runtime_dir: str | None,
        display_num: int | None = None,
        reason: str = "stop",
    ) -> dict[str, object]:
        self._stopping.set()
        tracked_pgids: list[int] = []
        exit_statuses: dict[str, int | None] = {}

        # 按相反顺序回收：应用 → Openbox → 可选 IBus 和 D-Bus → Xephyr
        for mp in reversed(self._managed):
            tracked_pgids.append(mp.pgid)
            self._terminate_process_group(mp)
            exit_statuses[mp.role] = mp.proc.returncode

        # 检查是否仍有残留后代进程
        residual: list[int] = []
        for pgid in tracked_pgids:
            left = _pids_in_pgid(pgid)
            if left:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                time.sleep(0.1)
                residual.extend(_pids_in_pgid(pgid))

        for fp in self._log_files:
            try:
                fp.close()  # type: ignore[attr-defined]
            except OSError:
                pass
        self._log_files.clear()

        if runtime_dir and os.path.isdir(runtime_dir):
            shutil.rmtree(runtime_dir, ignore_errors=True)

        # 清理 Xephyr 被 SIGKILL 后可能遗留的本工作区 X11 锁与 Unix socket
        if display_num is not None and not residual:
            for stale_path in (f"/tmp/.X{display_num}-lock", f"/tmp/.X11-unix/X{display_num}"):
                try:
                    if os.path.exists(stale_path):
                        os.unlink(stale_path)
                except OSError:
                    pass

        self._managed.clear()
        self._handle = None
        self._last_residual_pids = residual
        self._last_exit_statuses = exit_statuses
        return {
            "reason": reason,
            "exit_statuses": exit_statuses,
            "residual_pids": residual,
        }

    def _terminate_process_group(self, mp: _ManagedProc) -> None:
        proc = mp.proc
        pgid = mp.pgid

        if proc.poll() is None or _pids_in_pgid(pgid):
            try:
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass

            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                if proc.poll() is not None and not _pids_in_pgid(pgid):
                    break
                time.sleep(0.05)

            if proc.poll() is None or _pids_in_pgid(pgid):
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            pass

    def process_tree(self) -> list[ProcessRecord]:
        """返回当前受管进程快照（角色、PID、PPID、PGID、存活与退出状态）。"""
        records: list[ProcessRecord] = []
        for mp in list(self._managed):
            rc = mp.proc.poll()
            records.append(
                ProcessRecord(
                    role=mp.role,
                    pid=mp.proc.pid,
                    ppid=_read_ppid(mp.proc.pid),
                    pgid=mp.pgid,
                    cmd=mp.cmd_summary,
                    alive=(rc is None),
                    exit_status=rc,
                )
            )
        return records
