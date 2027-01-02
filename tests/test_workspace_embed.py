"""在无桌面环境中验证 Xephyr 命令、进程回收与子进程隔离。"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from collab_os import workspace
from collab_os.arbiter import ControlArbiter
from collab_os.executor import FakeExecutor, GuardedX11Executor
from collab_os.models import ErrorCode, WorkspaceConfig
from collab_os.workspace import WorkspaceError, WorkspaceHandle, WorkspaceManager


@pytest.fixture
def desktop(monkeypatch):
    manager = WorkspaceManager(WorkspaceConfig(screen_width=800, screen_height=600))
    spawned = {}
    terminated = []
    missing = set()
    probes = []
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("XAUTHORITY", "/host/Xauthority")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/host/bus")
    monkeypatch.setenv("IBUS_ADDRESS", "unix:path=/host/ibus")
    monkeypatch.setenv("IBUS_ADDRESS_FILE", "/host/ibus/address")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/host")
    monkeypatch.setenv("GTK_IM_MODULE", "host-ime")
    monkeypatch.setenv("WAYLAND_DISPLAY", "host-wayland")

    def popen(cmd, *, env, start_new_session, **kwargs):
        assert start_new_session
        proc = Mock(pid=2000000 + len(spawned), returncode=None)
        proc.poll.return_value = None
        role = Path(kwargs["stdout"].name).stem
        assert role not in spawned
        spawned[role] = SimpleNamespace(cmd=cmd, env=env.copy(), proc=proc)
        return proc

    def run(cmd, *, env, **kwargs):
        probes.append((cmd, env.copy()))
        if cmd[0] == "/bin/xauth":
            Path(cmd[2]).touch()
        if cmd[:2] == ["/bin/gsettings", "get"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="['xkb:us::eng', 'libpinyin']")
        if cmd[:2] == ["/bin/ibus", "list-engine"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="xkb:us::eng - English\nlibpinyin - Intelligent Pinyin")
        return subprocess.CompletedProcess(cmd, 0, stdout="libpinyin - Intelligent Pinyin")

    def terminate(mp):
        assert mp.pgid == mp.proc.pid
        terminated.append(mp.role)
        mp.proc.returncode = 0

    monkeypatch.setattr(workspace.shutil, "which", lambda name: None if name in missing else f"/bin/{name}")
    monkeypatch.setattr(workspace.subprocess, "Popen", popen)
    monkeypatch.setattr(workspace.subprocess, "run", run)
    monkeypatch.setattr(workspace.time, "sleep", lambda _: None)
    monkeypatch.setattr(workspace, "_pids_in_pgid", lambda _: [])
    monkeypatch.setattr(workspace, "find_free_display", lambda _: 78912345)
    monkeypatch.setattr(manager, "_terminate_process_group", terminate)
    monkeypatch.setattr(manager, "_is_snap_firefox", lambda _path: False)
    monkeypatch.setattr(manager, "_wait_xephyr_ready", Mock(return_value=(720, 480)))
    monkeypatch.setattr(manager, "_wait_socket", Mock(return_value=True))
    monkeypatch.setattr(manager, "_wait_app_window", Mock())
    monkeypatch.setattr(manager, "_watch_xephyr", lambda *args: None)
    try:
        yield SimpleNamespace(wm=manager, spawned=spawned, terminated=terminated, missing=missing, probes=probes)
    finally:
        if manager.handle is not None:
            manager.stop_all()


@pytest.mark.parametrize("xid", [True, False, -1, 0, 0x100000000, "123", 1.0, b"123"])
def test_bad_parent_rejected_before_resolving_host_or_starting_processes(xid):
    with pytest.raises(WorkspaceError, match="无效的 X11 嵌入父窗口 XID"):
        WorkspaceManager().start_workspace(parent_xid=xid)


def test_parent_is_optional_and_keyword_only():
    handle = WorkspaceHandle("old", 99, ":99", "/auth", "/dir", "mousepad", 100, 80)
    assert handle.parent_xid is None
    assert handle.ime_warning == ""
    with pytest.raises(TypeError):
        WorkspaceManager().start_workspace("mousepad", None, 123)


def test_standalone_preserves_original_command_and_dbus_wrapper(desktop):
    handle = desktop.wm.start_workspace("mousepad", None)
    assert handle.parent_xid is None
    assert (handle.screen_width, handle.screen_height) == (800, 600)
    assert list(desktop.spawned) == ["xephyr", "openbox", "mousepad"]
    assert desktop.spawned["openbox"].cmd == ["/bin/openbox"]
    assert not (Path(handle.runtime_dir) / "openbox_rc.xml").exists()
    assert desktop.spawned["xephyr"].cmd == [
        "/bin/Xephyr",
        handle.display_str,
        "-auth",
        handle.xauth_path,
        "-screen",
        "800x600",
        "-title",
        f"Xephyr {handle.display_str} Workspace",
    ]
    app = desktop.spawned["mousepad"]
    assert app.cmd == ["/bin/dbus-run-session", "--", "/bin/mousepad", "--disable-server"]
    assert "DBUS_SESSION_BUS_ADDRESS" not in app.env
    assert app.env["GTK_IM_MODULE"] == "host-ime"
    assert app.env["DISPLAY"] == handle.display_str


@pytest.mark.parametrize("xid", [1, 12345678, 0xFFFFFFFF])
def test_embedding_argument_order_real_geometry_and_isolated_ime(desktop, xid):
    manager = desktop.wm
    handle = manager.start_workspace("firefox", "about:blank", parent_xid=xid)
    assert handle.ime_warning == ""
    assert handle.parent_xid == xid and not hasattr(manager.config, "parent_xid")
    assert (handle.screen_width, handle.screen_height) == (720, 480)
    assert manager._wait_app_window.call_args.kwargs["screen_size"] == (720, 480)
    xephyr = desktop.spawned["xephyr"]
    assert xephyr.cmd == [
        "/bin/Xephyr",
        handle.display_str,
        "-auth",
        handle.xauth_path,
        "-parent",
        str(xid),
        "-screen",
        "800x600",
        "-resizeable",
        "-no-host-grab",
        "-title",
        f"Xephyr {handle.display_str} Workspace",
    ]
    assert xephyr.env["DISPLAY"] == ":0" and xephyr.env["XAUTHORITY"] == "/host/Xauthority"
    assert list(desktop.spawned) == ["xephyr", "dbus", "ibus", "openbox", "firefox"]
    bus, ibus, app = [desktop.spawned[name] for name in ("dbus", "ibus", "firefox")]
    assert "--nofork" in bus.cmd and "DBUS_SESSION_BUS_ADDRESS" not in bus.env
    assert "--xim" in ibus.cmd and not {"--daemonize", "-d", "--replace", "-r"}.intersection(ibus.cmd)
    assert app.cmd[0] == "/bin/firefox" and app.cmd[-1] == "about:blank"
    assert app.env["DBUS_SESSION_BUS_ADDRESS"] == ibus.env["DBUS_SESSION_BUS_ADDRESS"]
    assert app.env["IBUS_ADDRESS"] == ibus.env["IBUS_ADDRESS"]
    assert f"--address={app.env['DBUS_SESSION_BUS_ADDRESS']}" in bus.cmd
    assert f"--address={app.env['IBUS_ADDRESS']}" in ibus.cmd
    assert desktop.probes[-1] == (["/bin/ibus", "list-engine"], ibus.env)
    assert [cmd for cmd, env in desktop.probes if cmd[0] == "/bin/gsettings" and env == app.env] == [
        ["/bin/gsettings", "set", "org.freedesktop.ibus.general", "preload-engines", "['xkb:us::eng', 'libpinyin']"],
        ["/bin/gsettings", "set", "org.freedesktop.ibus.general", "use-system-keyboard-layout", "true"],
        ["/bin/gsettings", "get", "org.freedesktop.ibus.general", "preload-engines"],
    ]
    for env in (app.env, ibus.env):
        assert env["DISPLAY"] == handle.display_str
        assert env["XAUTHORITY"] == handle.xauth_path
        assert env["XDG_RUNTIME_DIR"] == handle.runtime_dir
        assert env["XDG_CONFIG_HOME"].startswith(handle.runtime_dir + "/")
        assert env["GTK_IM_MODULE"] == env["QT_IM_MODULE"] == "ibus"
        assert env["XMODIFIERS"] == "@im=ibus"
        assert "IBUS_ADDRESS_FILE" not in env and "WAYLAND_DISPLAY" not in env
        for key in ("DBUS_SESSION_BUS_ADDRESS", "IBUS_ADDRESS"):
            assert env[key].startswith(f"unix:path={handle.runtime_dir}/")
    assert os.environ["IBUS_ADDRESS"] == "unix:path=/host/ibus"
    assert manager.stop_all()["residual_pids"] == []
    assert desktop.terminated == list(reversed(desktop.spawned))
    assert not Path(handle.runtime_dir).exists() and manager.handle is None
    manager.stop_all()
    assert len(desktop.terminated) == 5


@pytest.mark.parametrize("missing", ["ibus-daemon", "dbus-daemon"])
def test_no_ime_or_private_bus_uses_application_session_and_configured_size(desktop, missing):
    desktop.missing.add(missing)
    desktop.wm._wait_xephyr_ready.return_value = None
    handle = desktop.wm.start_workspace(parent_xid=22)
    assert missing in handle.ime_warning
    assert (handle.screen_width, handle.screen_height) == (800, 600)
    assert list(desktop.spawned) == ["xephyr", "openbox", "mousepad"]
    app = desktop.spawned["mousepad"]
    assert app.cmd[:2] == ["/bin/dbus-run-session", "--"]
    assert "DBUS_SESSION_BUS_ADDRESS" not in app.env and "IBUS_ADDRESS" not in app.env


def test_bus_startup_failure_does_not_start_ibus_on_host(desktop):
    desktop.wm._wait_socket.return_value = False
    desktop.wm.start_workspace(parent_xid=22)
    assert "ibus" not in desktop.spawned
    assert desktop.spawned["mousepad"].cmd[0] == "/bin/dbus-run-session"
    desktop.wm.stop_all()
    assert desktop.terminated == ["mousepad", "openbox", "dbus", "xephyr"]


def test_failed_embed_never_retries_as_standalone_or_leaves_files(desktop):
    desktop.wm._wait_xephyr_ready.side_effect = WorkspaceError("BadWindow")
    with pytest.raises(WorkspaceError, match="BadWindow"):
        desktop.wm.start_workspace(parent_xid=42)
    assert list(desktop.spawned) == desktop.terminated == ["xephyr"]
    assert "-parent" in desktop.spawned["xephyr"].cmd
    assert not Path(desktop.spawned["xephyr"].cmd[3]).parent.exists()
    assert desktop.wm.handle is None


def test_failed_app_launch_reaps_ime_and_session(desktop):
    desktop.wm._wait_app_window.side_effect = WorkspaceError("app exited")
    with pytest.raises(WorkspaceError, match="app exited"):
        desktop.wm.start_workspace(parent_xid=42)
    assert desktop.terminated == ["mousepad", "openbox", "ibus", "dbus", "xephyr"]
    assert desktop.wm.process_tree() == []


def test_signal_during_headless_start_reaps_unattached_processes(desktop):
    desktop.wm._wait_app_window.side_effect = SystemExit(0)
    with pytest.raises(SystemExit):
        desktop.wm.start_workspace()
    assert desktop.terminated == ["mousepad", "openbox", "xephyr"]
    assert desktop.wm.handle is None
    assert not Path(desktop.spawned["mousepad"].env["XDG_RUNTIME_DIR"]).exists()
    assert desktop.wm.process_tree() == []


@pytest.mark.parametrize(
    "output, expected",
    [
        ("  dimensions:    999x500 pixels (254x100 millimeters)", (999, 500)),
        ("", None),
        ("dimensions: 0x0 pixels", None),
    ],
)
def test_probe_reads_workspace_root_or_allows_fallback(monkeypatch, output, expected):
    monkeypatch.setattr(workspace.os.path, "exists", lambda path: path == "/tmp/.X11-unix/X99")
    monkeypatch.setattr(workspace.shutil, "which", lambda name: "/bin/xdpyinfo")
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=output))
    monkeypatch.setattr(workspace.subprocess, "run", run)
    env = {"DISPLAY": ":99", "XAUTHORITY": "/private/Xauthority"}
    proc = Mock()
    proc.poll.return_value = None
    assert WorkspaceManager()._wait_xephyr_ready(proc, 99, env, 1.0) == expected
    assert run.call_args.kwargs["env"] == env and run.call_args.args[0][-1] == ":99"


@pytest.mark.parametrize("frozen, original", [(True, None), (True, ""), (False, "/system/lib")])
def test_frozen_child_env_restores_system_libraries_without_modifying_host(desktop, monkeypatch, frozen, original):
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/bundle/lib")
    monkeypatch.setenv("QT_PLUGIN_PATH", "/bundle/plugins")
    monkeypatch.setenv("QT_QPA_PLATFORM_PLUGIN_PATH", "/bundle/platforms")
    if original is None:
        monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    else:
        monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", original)

    handle = desktop.wm.start_workspace(parent_xid=9)
    executor_env = GuardedX11Executor(handle.display_str, handle.xauth_path)._ws_env()
    assert executor_env["DISPLAY"] == handle.display_str and "IBUS_ADDRESS" not in executor_env
    envs = [item.env for item in desktop.spawned.values()] + [env for _, env in desktop.probes] + [executor_env]
    for env in envs:
        assert env.get("LD_LIBRARY_PATH") == (original or None)
        assert "QT_PLUGIN_PATH" not in env and "QT_QPA_PLATFORM_PLUGIN_PATH" not in env
    assert os.environ["LD_LIBRARY_PATH"] == "/bundle/lib"
    assert os.environ["QT_PLUGIN_PATH"] == "/bundle/plugins"


@pytest.mark.parametrize("parent", [None, 42])
def test_xdg_config_and_data_are_fresh_for_every_launch(desktop, parent, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", "/host/config")
    monkeypatch.setenv("XDG_DATA_HOME", "/host/data")
    previous = set()
    for _ in range(2):
        handle = desktop.wm.start_workspace(parent_xid=parent)
        for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME"):
            path = Path(desktop.spawned["mousepad"].env[key])
            assert path.parent == Path(handle.runtime_dir) and path.is_dir()
            assert path not in previous and not list(path.iterdir())
            previous.add(path)
            (path / "unsaved").touch()
        desktop.wm.stop_all()
        assert all(not p.exists() for p in previous)
        desktop.spawned.clear()
    assert os.environ["XDG_CONFIG_HOME"] == "/host/config" and os.environ["XDG_DATA_HOME"] == "/host/data"


@pytest.mark.parametrize("template", [True, False])
def test_borderless_embedded_openbox_uses_private_rc_and_preserves_bindings(desktop, monkeypatch, template):
    original = Path.read_text

    def read(path, *args, **kwargs):
        if path == Path("/etc/xdg/openbox/rc.xml"):
            if not template:
                raise FileNotFoundError
            return (
                '<openbox_config xmlns="http://openbox.org/3.4/rc">'
                '<keyboard><keybind key="A-Tab"/></keyboard><applications></applications></openbox_config>'
            )
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    handle = desktop.wm.start_workspace(parent_xid=123)
    rc = Path(handle.runtime_dir) / "openbox_rc.xml"
    assert desktop.spawned["openbox"].cmd == ["/bin/openbox", "--config-file", str(rc)]
    root = ET.parse(rc).getroot()
    assert root.tag == "{http://openbox.org/3.4/rc}openbox_config"
    (rule,) = root.findall("./{*}applications/{*}application")
    assert rule.attrib == {"type": "normal"}
    assert rule.findtext("{*}decor") == "no" and rule.findtext("{*}maximized") == "true"
    if template:
        assert root.find("./{*}keyboard/{*}keybind[@key='A-Tab']") is not None
    desktop.wm.stop_all()
    assert not rc.exists()


def test_failed_ibus_socket_never_publishes_stale_ime_variables(desktop, monkeypatch):
    monkeypatch.setenv("QT_IM_MODULE", "host-ime")
    monkeypatch.setenv("XMODIFIERS", "@im=host")
    desktop.wm._wait_socket.side_effect = [True, False]
    handle = desktop.wm.start_workspace(parent_xid=1)
    assert "IBus" in handle.ime_warning and desktop.terminated == ["ibus"]
    for role in ("mousepad", "openbox"):
        env = desktop.spawned[role].env
        assert env["DBUS_SESSION_BUS_ADDRESS"].endswith("/bus")
        assert not {"IBUS_ADDRESS", "IBUS_ADDRESS_FILE", "GTK_IM_MODULE", "QT_IM_MODULE", "XMODIFIERS"} & env.keys()
    assert not any(cmd[0] in {"/bin/ibus", "/bin/gsettings"} for cmd, _ in desktop.probes)


def test_no_gsettings_selects_pinyin_on_private_bus(desktop):
    desktop.missing.add("gsettings")
    desktop.wm.start_workspace(parent_xid=42)
    assert (["/bin/ibus", "engine", "libpinyin"], desktop.spawned["mousepad"].env) in desktop.probes


@pytest.mark.parametrize("timeout_at", ["search", "xprop", "windowmove"])
def test_wait_app_window_retries_timeout_and_skips_restore_dialog(monkeypatch, timeout_at):
    monkeypatch.setattr(workspace.shutil, "which", lambda name: name)
    monkeypatch.setattr(workspace.time, "sleep", lambda _: None)
    commands = []
    expired = False

    def run(cmd, **kwargs):
        nonlocal expired
        commands.append(cmd)
        if timeout_at in cmd and not expired:
            expired = True
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        if cmd[1] == "search":
            output = "101\n102\n"
        elif cmd[0] == "xprop":
            kind = "DIALOG" if cmd[2] == "102" else "NORMAL"
            output = f"_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_{kind}\n"
        else:
            output = ""
        return subprocess.CompletedProcess(cmd, 0, stdout=output)

    monkeypatch.setattr(workspace.subprocess, "run", run)
    proc = Mock()
    proc.poll.return_value = None
    WorkspaceManager()._wait_app_window(proc, {}, "mousepad", 1, (1024, 680))
    assert expired
    assert ["xprop", "-id", "102", "_NET_WM_WINDOW_TYPE"] in commands
    assert commands[-1] == [
        "xdotool", "windowmove", "--sync", "101", "0", "0", "windowsize", "--sync", "101", "1024", "680",
        "windowactivate", "--sync", "101",
    ]
    assert not any("windowmove" in cmd and "102" in cmd for cmd in commands)


@pytest.mark.parametrize("arity", [1, 2])
def test_watchdog_sets_exit_event_first_and_supports_legacy_callback(arity):
    handle = WorkspaceHandle("ws-1", 99, ":99", "/auth", "/dir", "mousepad", 100, 80)
    calls = []

    def legacy(reason):
        calls.append((handle.exited.is_set(), reason))

    def current(reason, ws_id):
        calls.append((handle.exited.is_set(), reason, ws_id))

    manager = WorkspaceManager(on_xephyr_exit=legacy if arity == 1 else current)
    manager._handle = handle
    assert not handle.exited.is_set()
    manager._watch_xephyr(Mock(), "ws-1")
    assert calls == [(True, "xephyr_exited", "ws-1")[:arity + 1]]


def test_watchdog_before_attach_invalidates_token_and_old_id_cannot_stop_live_workspace():
    arbiter = ControlArbiter()
    manager = WorkspaceManager(on_xephyr_exit=arbiter.emergency_stop)
    manager._handle = WorkspaceHandle("gone", 99, ":99", "/auth", "/dir", "mousepad", 100, 80)
    token = arbiter.begin_launch_token()
    assert arbiter.bind_launch_workspace(token, "gone")
    manager._watch_xephyr(Mock(), "gone")
    assert manager.handle.exited.is_set()
    assert arbiter.attach_workspace("gone", FakeExecutor(), launch_token=token).code == ErrorCode.STOPPED
    assert arbiter.attach_workspace("replacement", FakeExecutor(), launch_token=arbiter.begin_launch_token()).ok
    manager._watch_xephyr(Mock(), "gone")
    assert arbiter.observe()[0].ok


def test_timeout_kills_only_managed_xephyr_before_regular_reaping(desktop, monkeypatch):
    handle = desktop.wm.start_workspace(parent_xid=42)
    arbiter = ControlArbiter(on_emergency_stop=desktop.wm.stop_all)
    executor = FakeExecutor()
    assert arbiter.attach_workspace(handle.workspace_id, executor).ok
    calls = []
    monkeypatch.setattr(executor, "release_all_keys", Mock(side_effect=TimeoutError("stuck")))

    def killpg(pgid, sig):
        calls.append((pgid, sig, list(desktop.terminated), executor.closed))

    monkeypatch.setattr(workspace.os, "killpg", killpg)
    result = arbiter.request_takeover()
    assert result.code == ErrorCode.HANDOFF_TIMEOUT
    assert result.data["cleanup_ok"] and not result.data["cleanup_error"]
    assert arbiter.snapshot()["cleanup_ok"] and "release_warning" in arbiter.recent_events()[-1].detail
    assert calls == [(desktop.spawned["xephyr"].proc.pid, signal.SIGKILL, [], False)]
    assert desktop.terminated == list(reversed(desktop.spawned)) and executor.closed
    assert not desktop.wm.last_residual_pids


@pytest.mark.parametrize("failure", ["config", "exited", "bus_exited", "missing_cli", "no_pinyin", "no_us", "settings"])
def test_ibus_failure_reaps_daemon_before_publishing_clean_environment(desktop, monkeypatch, failure):
    monkeypatch.setenv("QT_IM_MODULE", "host")
    monkeypatch.setenv("XMODIFIERS", "@im=host")
    manager = desktop.wm
    if failure == "config":
        monkeypatch.setattr(manager, "_configure_ibus", Mock(side_effect=RuntimeError("配置失败")))
    elif failure in ("exited", "bus_exited"):
        def die(_env):
            desktop.spawned["dbus" if failure == "bus_exited" else "ibus"].proc.poll.return_value = 1

        monkeypatch.setattr(manager, "_configure_ibus", die)
    elif failure == "missing_cli":
        desktop.missing.add("ibus")
    else:
        original = workspace.subprocess.run

        def run(cmd, **kwargs):
            if failure == "settings" and cmd[0] == "/bin/gsettings":
                raise subprocess.CalledProcessError(1, cmd)
            if cmd[1] == "list-engine":
                return subprocess.CompletedProcess(cmd, 0, stdout="libpinyin" if failure == "no_us" else "xkb:us::eng")
            return original(cmd, **kwargs)

        monkeypatch.setattr(workspace.subprocess, "run", run)

    handle = manager.start_workspace(parent_xid=123)
    assert "中文输入法不可用" in handle.ime_warning
    assert desktop.terminated == ["ibus"] and "ibus" not in [p.role for p in manager.process_tree()]
    for role in ("openbox", "mousepad"):
        env = desktop.spawned[role].env
        assert not {"IBUS_ADDRESS", "IBUS_ADDRESS_FILE", "GTK_IM_MODULE", "QT_IM_MODULE", "XMODIFIERS"} & env.keys()
        if failure == "bus_exited":
            assert "DBUS_SESSION_BUS_ADDRESS" not in env
        else:
            assert env["DBUS_SESSION_BUS_ADDRESS"].startswith(f"unix:path={handle.runtime_dir}/")
    assert manager.reset_input_method_for_agent() == (True, "")
    assert os.environ["IBUS_ADDRESS"] == "unix:path=/host/ibus"
    manager.stop_all()
    assert desktop.terminated.count("ibus") == 1


@pytest.mark.parametrize("initial", ["libpinyin", "xkb:us::eng"])
def test_ime_reset_uses_private_env_and_common_deadline_then_verifies_engine(desktop, monkeypatch, initial):
    manager = desktop.wm
    assert manager.reset_input_method_for_agent() == (True, "")
    handle = manager.start_workspace(parent_xid=123)
    observed = []
    budgets = []

    def run(cmd, *, env, timeout, check=True, **kwargs):
        assert env == desktop.spawned["ibus"].env
        observed.append(cmd)
        budgets.append(timeout)
        if cmd[:2] == ["/bin/gdbus", "call"] and cmd[-1] == "org.freedesktop.IBus.CurrentInputContext":
            return subprocess.CompletedProcess(cmd, 0, stdout="(objectpath '/org/freedesktop/IBus/InputContext_1',)\n")
        output = "xkb:us::eng\n" if cmd == ["/bin/ibus", "engine"] else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=output)

    monkeypatch.setattr(workspace.subprocess, "run", run)
    assert manager.reset_input_method_for_agent(0.8, workspace_id=handle.workspace_id) == (True, "")
    # Never sends synthetic Escape to application windows/dialogs.
    assert not any("xdotool" in cmd[0] for cmd in observed)
    probe = ["/bin/ibus", "engine"]
    assert observed[-2:] == [[*probe, "xkb:us::eng"], probe]
    assert 0 < budgets[-1] <= budgets[0] <= 0.8 and budgets == sorted(budgets, reverse=True)
    # Stale workspace_id cannot reset a newer workspace's IBus.
    ok_stale, reason_stale = manager.reset_input_method_for_agent(0.5, workspace_id="ws-other")
    assert not ok_stale and "切换" in reason_stale
    manager.stop_all()
    assert manager.reset_input_method_for_agent() == (True, "")


@pytest.mark.parametrize("failure", ["wrong_engine", "timeout", "deadline", "dead", "missing_ibus", "failed"])
def test_ime_reset_never_claims_success_without_engine_confirmation(desktop, monkeypatch, failure):
    manager = desktop.wm
    handle = manager.start_workspace(parent_xid=123)
    if failure == "timeout":
        monkeypatch.setattr(workspace.subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired("ibus", 0.1)))
    if failure == "dead":
        desktop.spawned["ibus"].proc.poll.return_value = 1
    if failure == "missing_ibus":
        desktop.missing.add("ibus")
    if failure == "failed":
        monkeypatch.setattr(workspace.subprocess, "run", Mock(side_effect=subprocess.CalledProcessError(1, "ibus")))
    ok, reason = manager.reset_input_method_for_agent(
        0 if failure == "deadline" else 0.5, workspace_id=handle.workspace_id
    )
    assert not ok and reason
    if failure == "wrong_engine":
        assert "xkb:us::eng" in reason and "libpinyin" in reason


def test_stop_lock_timeout_does_not_drop_handle_or_processes(desktop):
    manager = desktop.wm
    handle = manager.start_workspace(parent_xid=123)
    with ThreadPoolExecutor(1) as pool, manager._op_lock:
        start = time.monotonic()
        result = pool.submit(manager.stop_all, timeout_sec=0.03).result(0.6)
        assert time.monotonic() - start < 0.6
        assert not result["cleanup_ok"] and "超时" in result["cleanup_error"]
        assert manager.handle is handle and not desktop.terminated
    assert manager.stop_all(timeout_sec=0.1)["cleanup_ok"]


def test_retry_rechecks_proc_and_signals_surviving_group_after_handle_cleared(monkeypatch):
    from io import StringIO

    manager = WorkspaceManager()
    manager._handle = WorkspaceHandle("ws", 78912345, ":78912345", "/auth", "", "mousepad", 100, 80)
    manager._managed.append(workspace._ManagedProc("mousepad", Mock(returncode=0), 404, "mousepad"))
    monkeypatch.setattr(manager, "_terminate_process_group", Mock())
    monkeypatch.setattr(workspace.time, "sleep", lambda _: None)
    alive = True
    scanned = []
    sent = []

    def listdir(path):
        assert path == "/proc"
        scanned.append(alive)
        return ["413", "414", "415", "net"]

    def read_stat(path, *_args, **_kwargs):
        pid = int(path.split("/")[2])
        group = 404 if pid != 415 else 405
        state = "S" if alive and pid != 414 else "Z"
        return StringIO(f"{pid} (child) name) {state} 1 {group} 0")

    def signal_group(group, sig):
        nonlocal alive
        sent.append((group, sig))
        if len(sent) == 5:
            alive = False

    monkeypatch.setattr(workspace.os, "listdir", listdir)
    monkeypatch.setattr(workspace, "open", read_stat, raising=False)
    monkeypatch.setattr(workspace.os, "killpg", signal_group)
    arbiter = ControlArbiter(on_emergency_stop=manager.stop_all)
    assert arbiter.attach_workspace("ws", FakeExecutor()).ok
    first = arbiter.emergency_stop()
    assert first.data["residual_pids"] == [413] and not arbiter.snapshot()["cleanup_ok"]
    assert manager.handle is None and not manager.process_tree()
    assert manager._pending_pgids == {"mousepad": 404}
    with pytest.raises(WorkspaceError, match="未回收"):
        manager.start_workspace()
    retry = arbiter.retry_cleanup()
    assert not retry.ok and retry.data["residual_pids"] == [413]
    assert manager._pending_pgids == {"mousepad": 404} and manager.last_residual_pids == [413]
    assert arbiter.retry_cleanup().ok and not manager._pending_pgids and not manager.last_residual_pids
    assert arbiter.snapshot()["cleanup_ok"] and arbiter.snapshot()["cleanup_error"] == ""
    assert sent == [(404, signal.SIGKILL)] + [(404, signal.SIGTERM), (404, signal.SIGKILL)] * 2
    assert scanned == [True] * 7 + [False]
    assert manager.stop_all()["cleanup_ok"] and len(sent) == 5


def test_unreadable_proc_keeps_pending_group_for_later_verification(monkeypatch):
    manager = WorkspaceManager()
    manager._pending_pgids = {"mousepad": 404}
    scan = Mock(side_effect=[PermissionError("cannot scan"), []])
    monkeypatch.setattr(workspace, "_pids_in_pgid", scan)
    result = manager.stop_all()
    assert not result["cleanup_ok"] and "cannot scan" in result["cleanup_error"]
    assert manager._pending_pgids == {"mousepad": 404}
    assert manager.has_pending_cleanup() is True
    assert manager.stop_all()["cleanup_ok"] and not manager._pending_pgids
    assert manager.has_pending_cleanup() is False
    assert scan.call_count == 2


def test_retry_after_residual_still_unlinks_stale_x11_lock_and_socket(monkeypatch):
    manager = WorkspaceManager()
    manager._handle = WorkspaceHandle("ws-lock", 142, ":142", "/auth", "", "mousepad", 100, 80)
    manager._managed.append(workspace._ManagedProc("xephyr", Mock(returncode=0), 505, "Xephyr"))
    monkeypatch.setattr(manager, "_terminate_process_group", Mock())
    monkeypatch.setattr(workspace.time, "sleep", lambda _: None)
    monkeypatch.setattr(workspace.os, "killpg", lambda *_args: None)

    scan = Mock(side_effect=[[505], [505], [], []])
    monkeypatch.setattr(workspace, "_pids_in_pgid", scan)

    existing = {"/tmp/.X142-lock", "/tmp/.X11-unix/X142"}
    unlinked = []
    monkeypatch.setattr(workspace.os.path, "exists", lambda p: p in existing)
    monkeypatch.setattr(workspace.os, "unlink", lambda p: (unlinked.append(p), existing.discard(p)))

    first = manager.stop_all()
    assert not first["cleanup_ok"] and manager.handle is None
    assert unlinked == [] and manager.has_pending_cleanup() is True
    assert 142 in manager._pending_displays

    second = manager.stop_all()
    assert second["cleanup_ok"] is True
    assert set(unlinked) == {"/tmp/.X142-lock", "/tmp/.X11-unix/X142"}
    assert manager.has_pending_cleanup() is False


def test_workspace_child_env_strips_mcp_token(desktop, monkeypatch):
    monkeypatch.setenv("COLLAB_OS_MCP_TOKEN", "host-secret-mcp-token")
    handle = desktop.wm.start_workspace(parent_xid=42)
    executor_env = GuardedX11Executor(handle.display_str, handle.xauth_path)._ws_env()
    ws_env = desktop.wm._build_workspace_env(handle.display_str, handle.xauth_path, handle.runtime_dir)
    assert "COLLAB_OS_MCP_TOKEN" not in ws_env
    assert "COLLAB_OS_MCP_TOKEN" not in executor_env
    for item in desktop.spawned.values():
        assert "COLLAB_OS_MCP_TOKEN" not in item.env
    for _, env in desktop.probes:
        assert "COLLAB_OS_MCP_TOKEN" not in env
    assert os.environ["COLLAB_OS_MCP_TOKEN"] == "host-secret-mcp-token"


def test_snap_firefox_uses_snap_accessible_profile_xauth_and_cleans_up(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    wrapper = tmp_path / "firefox"
    wrapper.write_text("#!/bin/sh\nexec /snap/bin/firefox \"$@\"\n", encoding="utf-8")
    host_rt = tmp_path / "run_user_1000"
    host_rt.mkdir()
    (host_rt / "bus").write_text("", encoding="utf-8")
    ws_rt = tmp_path / "ws_rt"
    ws_rt.mkdir()
    ws_xauth = ws_rt / "Xauthority"
    ws_xauth.write_bytes(b"cookie")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(host_rt))
    monkeypatch.setattr(workspace.shutil, "which", lambda name: str(wrapper) if name == "firefox" else f"/bin/{name}")

    manager = WorkspaceManager()
    assert manager._is_snap_firefox(str(wrapper)) is True
    ws_env = {
        "DISPLAY": ":99",
        "XAUTHORITY": str(ws_xauth),
        "XDG_RUNTIME_DIR": str(ws_rt),
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/private_bus",
    }
    cmd, app_env = manager._prepare_app_launch(
        "firefox", str(ws_rt), str(ws_xauth), ws_env, "http://127.0.0.1:8080/sheet.html", "ws-snap1"
    )
    snap_dir = fake_home / "snap" / "firefox" / "common" / "collab_os_ws-snap1"
    assert cmd == [str(wrapper), "--no-remote", "--profile", str(snap_dir / "profile"), "http://127.0.0.1:8080/sheet.html"]
    assert app_env["DISPLAY"] == ":99"
    assert app_env["XAUTHORITY"] == str(snap_dir / "Xauthority")
    assert (snap_dir / "Xauthority").read_bytes() == b"cookie"
    assert app_env["XDG_RUNTIME_DIR"] == str(host_rt)
    assert app_env["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={host_rt / 'bus'}"
    assert str(snap_dir) in manager._pending_runtime_dirs

    # stop_all removes the snap workspace dir cleanly
    result = manager.stop_all()
    assert result["cleanup_ok"] is True
    assert not snap_dir.exists()
