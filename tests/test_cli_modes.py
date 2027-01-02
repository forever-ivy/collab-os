"""各模式只导入自己需要的 UI，并始终回收本机服务。"""

from __future__ import annotations

import builtins
import signal
import sys
import threading
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from collab_os import app
from collab_os.executor import FakeExecutor


@pytest.fixture
def services(monkeypatch):
    manager = Mock()
    manager.start_workspace.return_value = SimpleNamespace(
        workspace_id="ws-cli", display_str=":99", xauth_path="/test/Xauthority", exited=threading.Event()
    )
    manager.stop_all.return_value = {}
    manager.reset_input_method_for_agent.return_value = (True, "")
    server = Mock(endpoint_url="http://127.0.0.1:18765/mcp")
    server_cls = Mock(return_value=server)
    monkeypatch.setattr(app, "WorkspaceManager", Mock(return_value=manager))
    monkeypatch.setattr(app, "CollabMcpServer", server_cls)
    monkeypatch.setattr(app, "GuardedX11Executor", Mock(return_value=FakeExecutor()))
    handlers = {}

    def register(sig, handler):
        previous = handlers.get(sig, signal.SIG_DFL)
        handlers[sig] = handler
        return previous

    monkeypatch.setattr(signal, "signal", register)
    return SimpleNamespace(manager=manager, server=server, server_cls=server_cls, handlers=handlers)


def _forbid_ui(monkeypatch, *prefixes):
    original = builtins.__import__

    def check(name, *args, **kwargs):
        if name.startswith(prefixes):
            pytest.fail(f"不应导入 {name}")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", check)


def test_self_test_has_priority_over_headless_and_tk(monkeypatch, services):
    _forbid_ui(monkeypatch, "collab_os.ui", "collab_os.control_window", "PySide6", "shiboken6")
    self_test = Mock(return_value=17)
    monkeypatch.setattr(app, "_run_self_test", self_test)
    assert app.main(["--self-test", "--headless", "--ui", "tk", "--width", "960"]) == 17
    assert self_test.call_args.args[0].screen_width == 960
    services.server_cls.assert_not_called()
    app.WorkspaceManager.assert_not_called()


@pytest.mark.parametrize("ui", ["codex", "tk"])
def test_headless_uses_standalone_workspace_without_importing_ui(monkeypatch, services, ui):
    _forbid_ui(monkeypatch, "collab_os.ui", "collab_os.control_window", "PySide6", "shiboken6")

    def stop(_seconds):
        services.manager._on_xephyr_exit("xephyr_exited")

    monkeypatch.setattr(app.time, "sleep", stop)
    assert app.main(["--headless", "--ui", ui, "--app", "firefox", "--url", "about:blank"]) == 0
    services.manager.start_workspace.assert_called_once_with(app_preset="firefox", app_url="about:blank")
    app.GuardedX11Executor.assert_called_once_with(":99", "/test/Xauthority")
    services.manager.stop_all.assert_called_once_with("xephyr_exited")
    services.server.start.assert_called_once_with()
    services.server.stop.assert_called_once_with()


def test_tk_does_not_require_qt(monkeypatch, services):
    _forbid_ui(monkeypatch, "collab_os.ui", "PySide6", "shiboken6")
    module = ModuleType("collab_os.control_window")
    module.ControlWindow = Mock()
    monkeypatch.setitem(sys.modules, module.__name__, module)
    assert app.main(["--ui", "tk", "--always-on-top", "--no-overlay"]) == 0
    kwargs = module.ControlWindow.call_args.kwargs
    assert set(kwargs) == {"config", "workspace_manager", "arbiter", "mcp_url"}
    assert kwargs["workspace_manager"] is services.manager
    module.ControlWindow.return_value.run.assert_called_once_with()
    services.server.stop.assert_called_once_with()


@pytest.mark.parametrize(
    "args, on_top, overlay",
    [([], False, True), (["--ui", "codex", "--always-on-top", "--no-overlay"], True, False)],
)
def test_codex_options_and_signal_only_sets_shutdown_event(monkeypatch, services, args, on_top, overlay):
    _forbid_ui(monkeypatch, "collab_os.control_window")
    module = ModuleType("collab_os.ui.codex_window")

    def run(*, config, workspace_manager, arbiter, mcp_url, always_on_top, overlay_enabled, shutdown_event):
        assert always_on_top is on_top and overlay_enabled is overlay
        assert config is app.WorkspaceManager.call_args.kwargs["config"]
        assert workspace_manager is services.manager
        assert mcp_url == services.server.endpoint_url
        assert isinstance(shutdown_event, threading.Event) and not shutdown_event.is_set()
        assert arbiter.attach_workspace("ws-cli", FakeExecutor()).ok
        for sig in (signal.SIGINT, signal.SIGTERM):
            shutdown_event.clear()
            services.handlers[sig](sig, None)
            assert shutdown_event.is_set()
            assert arbiter.snapshot()["state"] == "IDLE"
            services.manager.stop_all.assert_not_called()
            services.server.stop.assert_not_called()
        assert arbiter.request_takeover().ok
        workspace_manager.reset_input_method_for_agent.return_value = (False, "私有 IBus 未响应")
        assert not arbiter.handback().ok
        assert arbiter.snapshot()["state"] == "HUMAN_CONTROL"
        workspace_manager.reset_input_method_for_agent.assert_called_once()
        return 23

    module.run_codex_ui = run
    monkeypatch.setitem(sys.modules, module.__name__, module)
    assert app.main(args) == 23
    services.manager.stop_all.assert_called_once_with("process_exit")
    services.server.stop.assert_called_once_with()
    assert all(handler == signal.SIG_DFL for handler in services.handlers.values())


@pytest.mark.parametrize("missing", ["PySide6", "PySide6.QtWidgets", "shiboken6", "collab_os.ui.theme", "other"])
def test_missing_qt_is_actionable_and_other_import_errors_propagate(monkeypatch, services, capsys, missing):
    original = builtins.__import__

    def import_error(name, *args, **kwargs):
        if name == "collab_os.ui.codex_window":
            raise ModuleNotFoundError(f"No module named {missing!r}", name=missing)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_error)
    if missing in ("collab_os.ui.theme", "other"):
        with pytest.raises(ModuleNotFoundError) as caught:
            app.main([])
        assert caught.value.name == missing
        assert "PySide6-Essentials" not in capsys.readouterr().err
    else:
        assert app.main([]) != 0
        stderr = capsys.readouterr().err
        assert "PySide6-Essentials" in stderr and "--ui tk" in stderr
    services.server.stop.assert_called_once_with()


@pytest.mark.parametrize("when", ["before", "during", "after"])
def test_headless_early_xephyr_exit_cannot_report_ready(services, monkeypatch, capsys, when):
    handle = services.manager.start_workspace.return_value
    attach = app.ControlArbiter.attach_workspace

    def race(arbiter, *args, **kwargs):
        if when == "during":
            services.manager._on_xephyr_exit("xephyr_exited", workspace_id=handle.workspace_id)
        result = attach(arbiter, *args, **kwargs)
        if when == "after":
            handle.exited.set()
        return result

    if when == "before":
        handle.exited.set()
    monkeypatch.setattr(app.ControlArbiter, "attach_workspace", race)
    assert app.main(["--headless"]) == 1
    output = capsys.readouterr()
    assert "无控制窗模式就绪" not in output.out and "启动失败" in output.err
    services.manager.stop_all.assert_called_once()
    services.server.stop.assert_called_once()


def test_self_test_fails_on_cleanup_error_even_without_residual_pids(services, capsys):
    services.manager.last_residual_pids = []
    services.manager.stop_all.side_effect = OSError("cleanup failed")
    assert app.main(["--self-test"]) == 1
    assert "cleanup failed" in capsys.readouterr().err
    services.manager.reset_input_method_for_agent.assert_called_once()
    services.server.start.assert_not_called()


def test_failed_standalone_start_revokes_its_launch_token(services):
    arbiter = app.ControlArbiter()
    services.manager.start_workspace.side_effect = app.WorkspaceError("启动失败")
    with pytest.raises(app.WorkspaceError, match="启动失败"):
        app._start_standalone(services.manager, arbiter)
    assert not arbiter.bind_launch_workspace(1, "late")
    services.manager.stop_all.assert_not_called()


def test_cli_does_not_accept_raw_mcp_token_flag():
    parser = app.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["--mcp-token", "secret-in-argv"])


def test_cli_token_file_env_and_ephemeral_cleanup(monkeypatch, services, capsys, tmp_path):
    from pathlib import Path

    def stop(_seconds):
        services.manager._on_xephyr_exit("xephyr_exited")

    monkeypatch.setattr(app.time, "sleep", stop)

    # 1. 指定 --mcp-token-file 时透传给 CollabMcpServer 且不删除用户文件
    explicit_file = tmp_path / "user.token"
    assert app.main(["--headless", "--mcp-token-file", str(explicit_file)]) == 0
    assert services.server_cls.call_args.kwargs["token_file"] == str(explicit_file)
    out = capsys.readouterr().out
    assert str(explicit_file) in out

    # 2. 通过环境变量提供令牌时不创建临时目录且绝不在输出中打印明文令牌
    secret_val = "super-secret-env-token-999"
    monkeypatch.setenv("COLLAB_OS_MCP_TOKEN", secret_val)
    assert app.main(["--headless"]) == 0
    assert services.server_cls.call_args.kwargs["token_file"] is None
    out = capsys.readouterr().out
    assert "COLLAB_OS_MCP_TOKEN" in out
    assert secret_val not in out

    # 3. 均未指定时自动生成临时 0700 目录与 mcp.token 路径，退出后自动清理
    monkeypatch.delenv("COLLAB_OS_MCP_TOKEN", raising=False)
    assert app.main(["--headless"]) == 0
    ephemeral_token_file = Path(services.server_cls.call_args.kwargs["token_file"])
    assert ephemeral_token_file.name == "mcp.token"
    assert not ephemeral_token_file.parent.exists()


def test_ruler_flag_propagates_to_headless_executor_and_config(monkeypatch, services):
    _forbid_ui(monkeypatch, "collab_os.ui", "collab_os.control_window", "PySide6", "shiboken6")

    def stop(_seconds):
        services.manager._on_xephyr_exit("xephyr_exited")

    monkeypatch.setattr(app.time, "sleep", stop)
    assert app.main(["--headless", "--ruler"]) == 0
    assert app.WorkspaceManager.call_args.kwargs["config"].observe_ruler is True
    app.GuardedX11Executor.assert_called_once_with(":99", "/test/Xauthority", draw_ruler=True)


def test_ruler_flag_propagates_to_codex_config(monkeypatch, services):
    _forbid_ui(monkeypatch, "collab_os.control_window")
    module = ModuleType("collab_os.ui.codex_window")
    seen = {}

    def run(*, config, **kwargs):
        seen["observe_ruler"] = config.observe_ruler
        return 0

    module.run_codex_ui = run
    monkeypatch.setitem(sys.modules, module.__name__, module)
    assert app.main(["--ui", "codex", "--ruler"]) == 0
    assert seen["observe_ruler"] is True
