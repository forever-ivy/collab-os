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

from .models import MCP_TOKEN_ENV_VAR, ProcessRecord, WorkspaceConfig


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
    ime_warning: str = ""


def _system_process_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """仅在外部程序的环境副本中撤销 PyInstaller 注入，保留执行器的最小环境。"""
    env = os.environ.copy() if base is None else base.copy()
    env.pop(MCP_TOKEN_ENV_VAR, None)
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
    if pgid <= 0:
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
        self._private_ibus: tuple[str, dict[str, str], _ManagedProc] | None = None
        self._pending_pgids: dict[str, int] = {}
        self._pending_displays: set[int] = set()
        self._pending_runtime_dirs: set[str] = set()
        self._watchdog_thread: threading.Thread | None = None
        self._last_residual_pids: list[int] = []
        self._last_exit_statuses: dict[str, int | None] = {}

    def has_pending_cleanup(self) -> bool:
        """是否存在尚未确认回收完成的工作区句柄、受管进程组或 X11 锁资源。"""
        return bool(self._handle is not None or self._pending_pgids or self._pending_displays)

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
        # 清空宿主 D-Bus、会话管理器地址及 MCP 认证令牌，避免受管应用复用主桌面单实例或越权调用 MCP
        env.pop("DBUS_SESSION_BUS_ADDRESS", None)
        env.pop("SESSION_MANAGER", None)
        env.pop("DESKTOP_STARTUP_ID", None)
        env.pop(MCP_TOKEN_ENV_VAR, None)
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

    def _prepare_ibus(self, env: dict[str, str], runtime_dir: str, workspace_id: str) -> str:
        """为嵌入应用准备独立会话。没有私有总线时绝不启动或替换宿主输入法。"""
        self._private_ibus = None
        for name in (
            "IBUS_ADDRESS",
            "IBUS_ADDRESS_FILE",
            "GTK_IM_MODULE",
            "QT_IM_MODULE",
            "XMODIFIERS",
            "DBUS_STARTER_ADDRESS",
            "DBUS_STARTER_BUS_TYPE",
            "DBUS_SESSION_BUS_ADDRESS",
            "DBUS_SESSION_BUS_PID",
            "DBUS_SESSION_BUS_WINDOWID",
            "WAYLAND_DISPLAY",
            "WAYLAND_SOCKET",
        ):
            env.pop(name, None)
        ibus_bin = shutil.which("ibus-daemon")
        dbus_bin = shutil.which("dbus-daemon")
        if not ibus_bin or not dbus_bin:
            return f"缺少 {'ibus-daemon' if not ibus_bin else 'dbus-daemon'}，工作区中文输入法不可用"

        bus_path = os.path.join(runtime_dir, "bus")
        bus_address = f"unix:path={bus_path}"
        ibus_path = os.path.join(runtime_dir, "ibus.sock")
        ibus_address = f"unix:path={ibus_path}"
        bus = ibus = None
        try:
            # 两个守护进程均以前台模式受管，不能 daemonize 或 --replace。
            bus = self._spawn(
                role="dbus",
                cmd=[dbus_bin, "--session", "--nofork", "--nopidfile", f"--address={bus_address}"],
                env=env.copy(),
                log_dir=runtime_dir,
            )
            if not self._wait_socket(bus, bus_path):
                return "私有 D-Bus 启动失败，工作区中文输入法不可用"
            env["DBUS_SESSION_BUS_ADDRESS"] = bus_address
            # 守护进程及其子进程使用私有环境副本，就绪前不向应用发布输入法地址。
            ime = {
                "IBUS_ADDRESS": ibus_address,
                "GTK_IM_MODULE": "ibus",
                "QT_IM_MODULE": "ibus",
                "XMODIFIERS": "@im=ibus",
            }
            private_env = {**env, **ime}
            ibus = self._spawn(
                role="ibus",
                cmd=[ibus_bin, "--xim", f"--address={ibus_address}"],
                env=private_env,
                log_dir=runtime_dir,
            )
            if not self._wait_socket(ibus, ibus_path):
                raise WorkspaceError("私有 IBus 套接字未就绪")
            self._configure_ibus(private_env)
            if bus.proc.poll() is not None:
                raise WorkspaceError("私有 D-Bus 已退出")
            if ibus.proc.poll() is not None:
                raise WorkspaceError("私有 ibus-daemon 已退出")
        except Exception as exc:  # noqa: BLE001 - 输入法可选，失败时撤销私有进程并向控制窗说明原因
            if ibus is not None:
                self._terminate_process_group(ibus)
                if _pids_in_pgid(ibus.pgid):
                    raise WorkspaceError("私有 IBus 初始化失败且无法终止进程组") from exc
                self._managed.remove(ibus)
            if bus is not None and bus.proc.poll() is not None:
                env.pop("DBUS_SESSION_BUS_ADDRESS", None)
            if isinstance(exc, subprocess.TimeoutExpired):
                reason = f"{os.path.basename(exc.cmd[0])} 配置超时"
            elif isinstance(exc, subprocess.CalledProcessError):
                reason = f"{os.path.basename(exc.cmd[0])} 配置失败（退出码 {exc.returncode}）"
            else:
                reason = str(exc) or type(exc).__name__
            warning = f"工作区中文输入法不可用，私有 IBus 初始化失败：{reason}"
            logging.getLogger(__name__).info("%s", warning)
            return warning
        self._private_ibus = (workspace_id, private_env, ibus)
        env.update(ime)
        return ""

    @staticmethod
    def _configure_ibus(env: dict[str, str]) -> None:
        def run(*cmd: str) -> str:
            return subprocess.run(
                list(cmd), env=env, capture_output=True, text=True, errors="replace", timeout=2, check=True
            ).stdout

        cli = shutil.which("ibus")
        settings = shutil.which("gsettings")
        if not cli:
            raise WorkspaceError("缺少 ibus 命令，无法确认输入引擎")
        if settings:
            schema = "org.freedesktop.ibus.general"
            run(settings, "set", schema, "preload-engines", "['xkb:us::eng', 'libpinyin']")
            run(settings, "set", schema, "use-system-keyboard-layout", "true")
            engines = run(settings, "get", schema, "preload-engines")
            if "libpinyin" not in engines or "xkb:us::eng" not in engines:
                raise WorkspaceError("IBus 预加载引擎配置校验失败")
        else:
            run(cli, "engine", "libpinyin")
            run(cli, "engine", "xkb:us::eng")
        available = run(cli, "list-engine")
        for engine in ("libpinyin", "xkb:us::eng"):
            if engine not in available:
                raise WorkspaceError(f"未检测到 IBus {engine} 引擎")

    def reset_input_method_for_agent(
        self,
        timeout_sec: float = 1.5,
        *,
        workspace_id: str | None = None,
    ) -> tuple[bool, str]:
        """在同一截止时间内重置私有 IBus 预编辑并切回英文引擎，严格校验目标工作区归属。"""
        private = self._private_ibus
        if private is None:
            handle = self._handle
            if workspace_id is not None and handle is not None and handle.workspace_id != workspace_id:
                return False, "目标工作区已切换，放弃输入法重置"
            return True, ""
        priv_ws_id, env, ibus = private
        if workspace_id is not None and priv_ws_id != workspace_id:
            return False, "目标工作区已切换，放弃输入法重置"
        deadline = time.monotonic() + timeout_sec

        def remaining() -> float:
            if self._private_ibus is not private or ibus.proc.poll() is not None:
                raise WorkspaceError("工作区私有 IBus 已退出或切换")
            if workspace_id is not None and (
                self._handle is not None and self._handle.workspace_id != workspace_id
            ):
                raise WorkspaceError("目标工作区已切换")
            budget = deadline - time.monotonic()
            if budget <= 0:
                raise TimeoutError
            return budget

        def run(*cmd: str, check: bool = True) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                list(cmd), env=env, capture_output=True, text=True, errors="replace",
                timeout=remaining(), check=check,
            )

        try:
            cli = shutil.which("ibus")
            if not cli:
                raise WorkspaceError("找不到 ibus 命令")
            # 直接在私有 IBus 环境中切回英文引擎 xkb:us::eng：既清空未提交拼音 preedit，
            # 又不向应用窗口发送合成 Escape，避免误关模态对话框。
            run(cli, "engine", "xkb:us::eng")
            engine = run(cli, "engine").stdout.strip()
            remaining()
            if engine != "xkb:us::eng":
                return False, f"私有 IBus 未切回 xkb:us::eng，当前为 {engine or '未知'}"
        except (TimeoutError, subprocess.TimeoutExpired):
            return False, "重置工作区私有 IBus 超时"
        except (WorkspaceError, OSError, subprocess.SubprocessError) as exc:
            return False, f"重置工作区私有 IBus 失败：{exc}"
        return True, ""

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
        rule = '<application type="normal"><decor>no</decor><maximized>true</maximized></application>'
        rc_path = Path(runtime_dir) / "openbox_rc.xml"
        rc_path.write_text(template.replace("</applications>", rule + "</applications>", 1), encoding="utf-8")
        return str(rc_path)

    @staticmethod
    def _is_snap_firefox(ff_bin: str) -> bool:
        """识别 Ubuntu 24.04 的 Snap Firefox 及其 /usr/bin/firefox 包装脚本。"""
        try:
            resolved = os.path.realpath(ff_bin)
        except OSError:
            resolved = ff_bin
        if "/snap/" in ff_bin or "/snap/" in resolved:
            return True
        try:
            with open(ff_bin, "rb") as fp:
                head = fp.read(4096)
            return b"/snap/bin/firefox" in head
        except OSError:
            return False

    @staticmethod
    def _write_firefox_profile_prefs(profile_dir: str) -> None:
        """为全新隔离的 Firefox 配置关闭首次启动弹窗与自动翻译浮层，避免遮挡任务页面。"""
        prefs = (
            'user_pref("browser.translations.automaticallyPopup", false);\n'
            'user_pref("datareporting.policy.firstRunURL", "");\n'
            'user_pref("datareporting.policy.dataSubmissionPolicyBypassNotification", true);\n'
            'user_pref("toolkit.telemetry.reportingpolicy.firstRun", false);\n'
            'user_pref("browser.startup.homepage_override.mstone", "ignore");\n'
            'user_pref("browser.shell.checkDefaultBrowser", false);\n'
            'user_pref("trailhead.firstrun.didSeeAboutWelcome", true);\n'
        )
        Path(profile_dir, "user.js").write_text(prefs, encoding="utf-8")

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
            self._write_firefox_profile_prefs(profile_dir)
            url = app_url or self.config.app_url
            return prefix + [ff_bin, "--no-remote", "--profile", profile_dir, url]

        raise WorkspaceError(f"不支持的应用预设: {app_preset}")

    def _prepare_app_launch(
        self,
        app_preset: str,
        runtime_dir: str,
        xauth_path: str,
        ws_env: dict[str, str],
        app_url: str | None,
        workspace_id: str,
    ) -> tuple[list[str], dict[str, str]]:
        """构造受管应用启动命令与环境；为 Ubuntu Snap Firefox 自动适配可见路径与 cgroup 追踪。"""
        if app_preset == "firefox":
            ff_bin = shutil.which("firefox")
            if not ff_bin:
                raise WorkspaceError("未找到 firefox 浏览器")
            if self._is_snap_firefox(ff_bin):
                # Snap 沙箱拥有独立 /tmp 挂载命名空间，且 snap run 需要通过用户 systemd1 追踪进程，
                # 不能套用无 systemd1 的 dbus-run-session，也不能把 profile/Xauthority 放在 /tmp 下。
                snap_root = os.path.join(os.path.expanduser("~"), "snap", "firefox", "common")
                os.makedirs(snap_root, mode=0o700, exist_ok=True)
                snap_ws_dir = os.path.join(snap_root, f"collab_os_{workspace_id}")
                os.makedirs(snap_ws_dir, mode=0o700, exist_ok=True)
                os.chmod(snap_ws_dir, 0o700)
                self._pending_runtime_dirs.add(snap_ws_dir)

                profile_dir = os.path.join(snap_ws_dir, "profile")
                os.makedirs(profile_dir, mode=0o700, exist_ok=True)
                self._write_firefox_profile_prefs(profile_dir)
                snap_xauth = os.path.join(snap_ws_dir, "Xauthority")
                shutil.copy2(xauth_path, snap_xauth)
                os.chmod(snap_xauth, 0o600)

                app_env = ws_env.copy()
                app_env["XAUTHORITY"] = snap_xauth
                host_runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
                if os.path.isdir(host_runtime):
                    app_env["XDG_RUNTIME_DIR"] = host_runtime
                    host_bus = os.path.join(host_runtime, "bus")
                    if os.path.exists(host_bus):
                        app_env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={host_bus}"
                    else:
                        app_env.pop("DBUS_SESSION_BUS_ADDRESS", None)
                else:
                    app_env.pop("DBUS_SESSION_BUS_ADDRESS", None)
                url = app_url or self.config.app_url
                return [ff_bin, "--no-remote", "--profile", profile_dir, url], app_env

        cmd = self._build_app_command(
            app_preset, runtime_dir, app_url, has_session="DBUS_SESSION_BUS_ADDRESS" in ws_env
        )
        return cmd, ws_env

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
            if self._pending_pgids or self._pending_displays:
                raise WorkspaceError("上轮工作区仍有受管资源未回收，请先重试清理")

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
                ime_warning = ""
                if parent_xid is not None:
                    screen_size = detected_size or screen_size
                    ime_warning = self._prepare_ibus(ws_env, runtime_dir, workspace_id)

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
                app_cmd, app_env = self._prepare_app_launch(
                    preset, runtime_dir, xauth_path, ws_env, app_url, workspace_id
                )
                app_mp = self._spawn(
                    role=preset,
                    cmd=app_cmd,
                    env=app_env,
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
                    ime_warning=ime_warning,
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

    def stop_all(
        self, reason: str = "stop", *, force_xephyr: bool = False, timeout_sec: float | None = None
    ) -> dict[str, object]:
        """幂等回收所有受管进程组。交接超时时先中断本工作区 X11 服务。"""
        if not self._op_lock.acquire(timeout=-1 if timeout_sec is None else max(0.0, timeout_sec)):
            return {
                "reason": reason, "cleanup_ok": False, "cleanup_error": "等待工作区清理锁超时",
                "residual_pids": self.last_residual_pids, "exit_statuses": self.last_exit_statuses,
            }
        try:
            runtime_dir = self._handle.runtime_dir if self._handle else None
            display_num = self._handle.display_num if self._handle else None
            return self._stop_all_locked(
                runtime_dir=runtime_dir, display_num=display_num, reason=reason, force_xephyr=force_xephyr
            )
        finally:
            self._op_lock.release()

    def _stop_all_locked(
        self,
        runtime_dir: str | None,
        display_num: int | None = None,
        reason: str = "stop",
        *,
        force_xephyr: bool = False,
    ) -> dict[str, object]:
        self._stopping.set()
        self._private_ibus = None
        tracked_pgids = self._pending_pgids.copy()
        exit_statuses = self.last_exit_statuses
        errors: list[str] = []

        if force_xephyr:
            for mp in self._managed:
                if mp.role == "xephyr" and mp.proc.poll() is None:
                    try:
                        os.killpg(mp.pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except OSError as exc:
                        errors.append(f"强制关闭 Xephyr 失败：{exc}")
                    break

        # 按相反顺序回收：应用 → Openbox → 可选 IBus 和 D-Bus → Xephyr
        for mp in reversed(self._managed):
            tracked_pgids[mp.role] = mp.pgid
            try:
                self._terminate_process_group(mp)
            except OSError as exc:
                errors.append(f"终止 {mp.role} 进程组失败：{exc}")
            exit_statuses[mp.role] = mp.proc.returncode

        # 进程组首进程退出后仍可能有后代。重试先扫描，避免给已消失的组发送信号。
        residual: list[int] = []
        pending: dict[str, int] = {}
        for role, pgid in tracked_pgids.items():
            left = []
            try:
                left = _pids_in_pgid(pgid)
                signals = (signal.SIGTERM, signal.SIGKILL) if role in self._pending_pgids else (signal.SIGKILL,)
                for sig in signals:
                    if not left:
                        break
                    try:
                        os.killpg(pgid, sig)
                    except ProcessLookupError:
                        pass
                    time.sleep(0.1)
                    left = _pids_in_pgid(pgid)
            except OSError as exc:
                # 无法确认退出时不得忘掉 PGID，即使本轮没读到任何 PID。
                pending[role] = pgid
                errors.append(f"回收或核查 {role} 进程组 {pgid} 失败：{exc}")
            if left:
                pending[role] = pgid
                residual.extend(left)

        if runtime_dir:
            self._pending_runtime_dirs.add(runtime_dir)
        if display_num is not None:
            self._pending_displays.add(display_num)

        if not pending:
            for rdir in list(self._pending_runtime_dirs):
                if os.path.isdir(rdir):
                    shutil.rmtree(rdir, ignore_errors=True)
                if not os.path.exists(rdir):
                    self._pending_runtime_dirs.discard(rdir)

            # 清理 Xephyr 被 SIGKILL 后可能遗留的本工作区 X11 锁与 Unix socket（支持跨重试持久化显示号）
            for disp in list(self._pending_displays):
                stale_ok = True
                for stale_path in (f"/tmp/.X{disp}-lock", f"/tmp/.X11-unix/X{disp}"):
                    try:
                        if os.path.exists(stale_path):
                            os.unlink(stale_path)
                    except OSError as exc:
                        stale_ok = False
                        errors.append(f"清理 X11 锁 {stale_path} 失败：{exc}")
                if stale_ok:
                    self._pending_displays.discard(disp)

        self._managed.clear()
        self._handle = None
        self._pending_pgids = pending
        self._last_residual_pids = residual
        self._last_exit_statuses = exit_statuses
        if residual:
            errors.append(f"残留受管进程: {residual}")
        return {
            "reason": reason,
            "exit_statuses": self.last_exit_statuses,
            "residual_pids": self.last_residual_pids,
            "cleanup_ok": self._handle is None and not pending and not self._pending_displays and not errors,
            "cleanup_error": "；".join(errors),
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
