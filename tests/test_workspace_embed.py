"""在无桌面环境中验证 Xephyr 命令、进程回收与子进程隔离。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from collab_os import workspace
from collab_os.executor import GuardedX11Executor
from collab_os.models import WorkspaceConfig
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
    with pytest.raises(TypeError):
        WorkspaceManager().start_workspace("mousepad", None, 123)


def test_standalone_preserves_original_command_and_dbus_wrapper(desktop):
    handle = desktop.wm.start_workspace("mousepad", None)
    assert handle.parent_xid is None
    assert (handle.screen_width, handle.screen_height) == (800, 600)
    assert list(desktop.spawned) == ["xephyr", "openbox", "mousepad"]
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
