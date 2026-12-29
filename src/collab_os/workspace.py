"""Linux Xephyr 虚拟工作区进程生命周期与环境隔离管理。"""

from __future__ import annotations

import inspect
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
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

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
    exited: threading.Event = field(default_factory=threading.Event)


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
        on_xephyr_exit: Callable[..., object] | None = None,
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
        # Mousepad 会同时从配置和数据目录恢复会话，独立、自检与嵌入模式都必须隔离。
        for name, subdir in (("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data")):
            env[name] = os.path.join(runtime_dir, subdir)
            os.makedirs(env[name], mode=0o700, exist_ok=True)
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
        # 子进程持有自己的日志描述符，父进程无需等到工作区回收才关闭。
        with open(log_path, "wb") as log_fp:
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
            "GTK_IM_MODULE",
            "QT_IM_MODULE",
            "XMODIFIERS",
            "DBUS_STARTER_ADDRESS",
            "DBUS_STARTER_BUS_TYPE",
            "DBUS_SESSION_BUS_PID",
            "DBUS_SESSION_BUS_WINDOWID",
            "WAYLAND_DISPLAY",
            "WAYLAND_SOCKET",
        ):
            env.pop(name, None)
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
            # 守护进程及其子进程使用私有环境副本，就绪前不向应用发布输入法地址。
            ime = {
                "IBUS_ADDRESS": ibus_address,
                "GTK_IM_MODULE": "ibus",
                "QT_IM_MODULE": "ibus",
                "XMODIFIERS": "@im=ibus",
            }
            ibus = self._spawn(
                role="ibus",
                cmd=[ibus_bin, "--xim", f"--address={ibus_address}"],
                env={**env, **ime},
                log_dir=runtime_dir,
            )
            if not self._wait_socket(ibus, ibus_path):
                return
            env.update(ime)
            self._configure_ibus(env)
        except (OSError, subprocess.SubprocessError) as exc:
            logging.getLogger(__name__).info("工作区 IBus 初始化未完成：%s", exc)

    @staticmethod
    def _configure_ibus(env: dict[str, str]) -> None:
        def run(*cmd: str) -> str:
            return subprocess.run(
                list(cmd), env=env, capture_output=True, text=True, errors="replace", timeout=2, check=True
            ).stdout

        cli = shutil.which("ibus")
        settings = shutil.which("gsettings")
        configured = False
        if settings:
            schema = "org.freedesktop.ibus.general"
            try:
                run(settings, "set", schema, "preload-engines", "['xkb:us::eng', 'libpinyin']")
                run(settings, "set", schema, "use-system-keyboard-layout", "true")
                engines = run(settings, "get", schema, "preload-engines")
                configured = "libpinyin" in engines and "xkb:us::eng" in engines
            except (OSError, subprocess.SubprocessError) as exc:
                logging.getLogger(__name__).info("工作区 IBus 预加载配置失败：%s", exc)
        if cli:
            if not configured:
                run(cli, "engine", "libpinyin")
            if "libpinyin" not in run(cli, "list-engine"):
                logging.getLogger(__name__).info("工作区未检测到 IBus libpinyin 引擎")

    @staticmethod
    def _embedded_openbox_config(runtime_dir: str) -> str:
        """保留系统键鼠绑定，只对嵌入显示器取消装饰并最大化应用。"""
        try:
            template = Path("/etc/xdg/openbox/rc.xml").read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            template = ""
        if "</applications>" not in template:
            template = (
                '<openbox_config xmlns="http://openbox.org/3.4/rc">'
                "<applications></applications></openbox_config>"
            )
        rule = '<application class="*"><decor>no</decor><maximized>true</maximized></application>'
        rc_path = Path(runtime_dir) / "openbox_rc.xml"
        rc_path.write_text(template.replace("</applications>", rule + "</applications>", 1), encoding="utf-8")
        return str(rc_path)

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
                openbox_cmd = [openbox_bin]
                if parent_xid is not None:
                    openbox_cmd.extend(["--config-file", self._embedded_openbox_config(runtime_dir)])
                ob_mp = self._spawn(
                    role="openbox",
                    cmd=openbox_cmd,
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

            except BaseException:
                # 无头启动期间 SIGTERM 会触发 SystemExit，尚未挂载的进程仍需回收。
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
        xprop = shutil.which("xprop")
        deadline = time.monotonic() + timeout_sec

        def run(cmd: list[str], limit: float) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                cmd, env=ws_env, capture_output=True, text=True, errors="replace",
                timeout=min(limit, max(0.01, deadline - time.monotonic())), check=False,
            )

        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise WorkspaceError(f"目标应用 {preset} 启动后提前退出（退出码 {proc.returncode}）")
            if not xdotool or not xprop:
                # 无法确认窗口类型时由窗口管理器安排布局，避免强制缩放固定尺寸对话框。
                return
            try:
                found = run([xdotool, "search", "--onlyvisible", "--class", preset], 2)
                for win in reversed(found.stdout.splitlines()):
                    if not win.isdigit() or time.monotonic() >= deadline:
                        continue
                    prop = run([xprop, "-id", win, "_NET_WM_WINDOW_TYPE"], 1)
                    kind = prop.stdout.partition("=")[2].split(",")[0].strip()
                    if prop.returncode or kind != "_NET_WM_WINDOW_TYPE_NORMAL":
                        continue
                    placed = run(
                        [
                            xdotool, "windowmove", "--sync", win, "0", "0",
                            "windowsize", "--sync", win, str(screen_size[0]), str(screen_size[1]),
                            "windowactivate", "--sync", win,
                        ],
                        3,
                    )
                    if placed.returncode == 0:
                        time.sleep(0.35)
                        return
            except subprocess.TimeoutExpired:
                # 窗口可能在枚举后消失或正在切换状态，重新枚举且不延长总截止时间。
                pass
            time.sleep(0.2)
        # Firefox 首次冷启动可能稍慢，只要进程存活不阻断启动

    def _watch_xephyr(self, xephyr_proc: subprocess.Popen[bytes], workspace_id: str) -> None:
        handle = self._handle
        xephyr_proc.wait()
        if handle is None or handle.workspace_id != workspace_id:
            return
        handle.exited.set()
        callback = self._on_xephyr_exit
        if self._stopping.is_set() or self._handle is not handle or callback is None:
            return
        # 先匹配签名，不能把回调内部的 TypeError 当成旧签名并重复执行。
        signature = inspect.signature(callback)
        try:
            signature.bind("xephyr_exited", workspace_id)
        except TypeError:
            if "workspace_id" in signature.parameters:
                callback("xephyr_exited", workspace_id=workspace_id)
            else:
                callback("xephyr_exited")
        else:
            callback("xephyr_exited", workspace_id)

    def stop_all(self, reason: str = "stop", *, force_xephyr: bool = False) -> dict[str, object]:
        """幂等回收所有受管进程组。交接超时时先中断本工作区 X11 服务。"""
        with self._op_lock:
            runtime_dir = self._handle.runtime_dir if self._handle else None
            display_num = self._handle.display_num if self._handle else None
            return self._stop_all_locked(
                runtime_dir=runtime_dir, display_num=display_num, reason=reason, force_xephyr=force_xephyr
            )

    def _stop_all_locked(
        self,
        runtime_dir: str | None,
        display_num: int | None = None,
        reason: str = "stop",
        *,
        force_xephyr: bool = False,
    ) -> dict[str, object]:
        self._stopping.set()
        tracked_pgids: list[int] = []
        exit_statuses: dict[str, int | None] = {}

        if force_xephyr:
            for mp in self._managed:
                if mp.role == "xephyr" and mp.proc.poll() is None:
                    try:
                        os.killpg(mp.pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    break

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
