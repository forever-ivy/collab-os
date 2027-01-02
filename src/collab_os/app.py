"""collab-os 统一启动入口：中文控制窗 + 本机回环 MCP 服务 + 打包自检模式。"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time

from collab_os.arbiter import ControlArbiter
from collab_os.executor import GuardedX11Executor
from collab_os.mcp_server import MCP_TOKEN_ENV_VAR, CollabMcpServer
from collab_os.models import ControlState, ErrorCode, WorkspaceConfig
from collab_os.workspace import WorkspaceError, WorkspaceHandle, WorkspaceManager


def _start_standalone(
    wm: WorkspaceManager,
    arbiter: ControlArbiter,
    *,
    draw_ruler: bool | None = None,
    **options: str,
) -> WorkspaceHandle:
    """独立模式与自检共用启动栅栏，避免 watchdog 早退后仍发布就绪。"""
    token = arbiter.begin_launch_token()
    handle = None
    executor = None
    attached = False
    try:
        handle = wm.start_workspace(**options)
        if not arbiter.bind_launch_workspace(token, handle.workspace_id):
            raise WorkspaceError("工作区启动已取消")
        if handle.exited.is_set():
            raise WorkspaceError("Xephyr 在挂载前退出")
        use_ruler = (
            draw_ruler is True
            if draw_ruler is not None
            else (getattr(getattr(wm, "config", None), "observe_ruler", False) is True)
        )
        executor = (
            GuardedX11Executor(handle.display_str, handle.xauth_path, draw_ruler=True)
            if use_ruler
            else GuardedX11Executor(handle.display_str, handle.xauth_path)
        )
        result = arbiter.attach_workspace(
            handle.workspace_id, executor, display_str=handle.display_str, launch_token=token
        )
        if not result.ok:
            raise WorkspaceError(result.message)
        attached = True
        if handle.exited.is_set():
            arbiter.emergency_stop("xephyr_exited", workspace_id=handle.workspace_id)
            raise WorkspaceError("Xephyr 在挂载时退出")
        return handle
    finally:
        if not attached:
            arbiter.cancel_launch_token(token)
        if not attached and handle is not None:
            try:
                if executor is not None:
                    executor.close()
            finally:
                wm.stop_all("attach_failed")


def _run_self_test(config: WorkspaceConfig) -> int:
    """E6 移动目录/换机打包自检：独立启动工作区、验证短接管交还、迟到拦截与零残留回收。"""
    wm = WorkspaceManager(config=config)
    arbiter = ControlArbiter(
        max_text_len=config.max_text_len,
        handoff_timeout_sec=config.handoff_timeout_sec,
        driver_label="bundle_self_test",
        trial_label="E6_self_test",
        on_emergency_stop=wm.stop_all,
    )
    arbiter.set_handback_reset_ime_callback(wm.reset_input_method_for_agent)
    wm._on_xephyr_exit = arbiter.emergency_stop

    report: dict[str, object] = {
        "cwd": os.getcwd(),
        "executable": sys.executable,
        "host_display": os.environ.get("DISPLAY", ""),
    }
    try:
        handle = _start_standalone(wm, arbiter, draw_ruler=config.observe_ruler, app_preset="mousepad")

        obs_resp, obs = arbiter.observe("self_test_initial")
        assert obs_resp.ok and obs is not None, obs_resp.message
        old_vid = obs.view_id
        old_gen = obs.generation

        # 短文本输入（含中文）
        t_resp = arbiter.type_text(old_vid, "周五上午", generation=old_gen)
        assert t_resp.ok, t_resp.message

        # 重放已消费 view_id 必须拒绝
        replay = arbiter.type_text(old_vid, "重放", generation=old_gen)
        assert not replay.ok and replay.code == ErrorCode.STALE_VIEW, replay.to_dict()

        # 人工接管 → 人工期间拒绝 → 交还 → 迟到旧代次拒绝
        tk_resp = arbiter.request_takeover("self_test")
        assert tk_resp.ok and tk_resp.state == ControlState.HUMAN_CONTROL, tk_resp.to_dict()

        blocked = arbiter.type_text(old_vid, "越权", generation=tk_resp.generation)
        assert not blocked.ok and blocked.code == ErrorCode.HUMAN_IN_CONTROL, blocked.to_dict()

        hb_resp = arbiter.handback()
        assert hb_resp.ok and hb_resp.state == ControlState.AGENT_RUNNING, hb_resp.to_dict()

        late = arbiter.type_text(old_vid, "迟到覆盖", generation=old_gen)
        assert not late.ok and late.code == ErrorCode.STALE_GENERATION, late.to_dict()

        # 急停并校验残留进程为 0
        stop_resp = arbiter.emergency_stop("self_test_done")
        assert stop_resp.state == ControlState.STOPPED, stop_resp.to_dict()
        assert stop_resp.data["cleanup_ok"], stop_resp.to_dict()
        residuals = wm.last_residual_pids
        assert len(residuals) == 0, f"发现残留受管进程: {residuals}"

        report.update(
            {
                "status": "PASS",
                "workspace_id": handle.workspace_id,
                "display": handle.display_str,
                "image_size": [obs.width, obs.height],
                "replay_code": replay.code.value,
                "human_blocked_code": blocked.code.value,
                "late_code": late.code.value,
                "residual_pids": residuals,
                "exit_statuses": wm.last_exit_statuses,
            }
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:  # noqa: BLE001 - 自检入口必须清理工作区并输出失败报告
        arbiter.emergency_stop("self_test_error")
        report["status"] = "FAIL"
        report["error"] = str(exc)
        print(json.dumps(report, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="collab-os",
        description="Linux 虚拟桌面人机协同与控制权管理系统",
        allow_abbrev=False,
    )
    p.add_argument("--app", choices=["mousepad", "firefox"], default="mousepad", help="工作区默认应用")
    p.add_argument("--url", default="https://excel.cloud.microsoft", help="Firefox 预设打开的网址")
    p.add_argument("--width", type=int, default=1024, help="虚拟桌面宽度")
    p.add_argument("--height", type=int, default=680, help="虚拟桌面高度")
    p.add_argument("--display-start", type=int, default=99, help="虚拟显示起始编号")
    p.add_argument("--mcp-port", type=int, default=18765, help="本机回环 MCP 服务端口")
    p.add_argument(
        "--mcp-token-file",
        default=None,
        help="MCP Bearer 令牌文件路径（权限须为 0600；不存在时自动生成写入，避免通过命令行参数传递明文密钥）",
    )
    p.add_argument("--log-path", default=None, help="JSONL 审计日志写入路径")
    p.add_argument("--headless", action="store_true", help="无控制窗模式（仅启动工作区与本机 MCP 服务）")
    p.add_argument("--self-test", action="store_true", help="运行打包移动目录自检并退出")
    p.add_argument("--ui", choices=["codex", "tk"], default="codex", help="控制窗类型，默认 Codex 小窗")
    p.add_argument("--always-on-top", action="store_true", help="Codex 小窗启动时置顶")
    p.add_argument("--no-overlay", action="store_true", help="关闭 Codex 透明动画，保留物理输入门禁")
    p.add_argument(
        "--ruler",
        action="store_true",
        help="在 observe 返回给 MCP 的截图副本上叠加 100px 轻量坐标标尺，辅助视觉模型精确定位",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = WorkspaceConfig(
        screen_width=args.width,
        screen_height=args.height,
        app_preset=args.app,
        app_url=args.url,
        display_start=args.display_start,
        mcp_host="127.0.0.1",
        mcp_port=args.mcp_port,
        mcp_token_file=args.mcp_token_file,
        log_path=args.log_path,
        observe_ruler=args.ruler,
    )

    if args.self_test:
        return _run_self_test(config)

    wm = WorkspaceManager(config=config)
    arbiter = ControlArbiter(
        max_text_len=config.max_text_len,
        handoff_timeout_sec=config.handoff_timeout_sec,
        driver_label="dsh_mcp",
        trial_label="interactive",
        log_path=config.log_path,
        on_emergency_stop=wm.stop_all,
    )
    arbiter.set_handback_reset_ime_callback(wm.reset_input_method_for_agent)
    wm._on_xephyr_exit = arbiter.emergency_stop

    ephemeral_token_dir: str | None = None
    token_file_path: str | None = config.mcp_token_file
    if token_file_path is None and MCP_TOKEN_ENV_VAR not in os.environ:
        xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
        base_dir = (
            xdg_runtime
            if xdg_runtime and os.path.isdir(xdg_runtime) and os.access(xdg_runtime, os.W_OK | os.X_OK)
            else tempfile.gettempdir()
        )
        ephemeral_token_dir = tempfile.mkdtemp(prefix="collab_os_mcp_", dir=base_dir)
        if os.name == "posix":
            os.chmod(ephemeral_token_dir, 0o700)
        token_file_path = os.path.join(ephemeral_token_dir, "mcp.token")

    mcp_server: CollabMcpServer | None = None
    try:
        mcp_server = CollabMcpServer(
            arbiter,
            host=config.mcp_host,
            port=config.mcp_port,
            token_file=token_file_path,
        )
        mcp_server.start()
    except BaseException:
        if mcp_server is not None:
            mcp_server.stop()
        if ephemeral_token_dir is not None:
            shutil.rmtree(ephemeral_token_dir, ignore_errors=True)
        raise

    print(f"[collab-os] 本机 MCP 服务已启动: {mcp_server.endpoint_url}", flush=True)
    if token_file_path is not None:
        print(f"[collab-os] MCP 认证令牌文件 (0600): {token_file_path}", flush=True)
    else:
        print(f"[collab-os] MCP 认证已启用（令牌来源: 环境变量 {MCP_TOKEN_ENV_VAR}）", flush=True)

    shutdown_event = threading.Event() if not args.headless and args.ui == "codex" else None

    def _handle_sig(_signum: int, _frame: object) -> None:
        if shutdown_event is not None:
            shutdown_event.set()
            return
        arbiter.emergency_stop("signal_interrupt")
        sys.exit(0)

    previous_int = signal.signal(signal.SIGINT, _handle_sig)
    previous_term = signal.signal(signal.SIGTERM, _handle_sig)

    try:
        if args.headless:
            try:
                handle = _start_standalone(
                    wm,
                    arbiter,
                    draw_ruler=config.observe_ruler,
                    app_preset=config.app_preset,
                    app_url=config.app_url,
                )
            except WorkspaceError as exc:
                print(f"[collab-os] 无控制窗模式启动失败: {exc}", file=sys.stderr)
                return 1
            print(
                f"[collab-os] 无控制窗模式就绪: workspace={handle.workspace_id} display={handle.display_str}",
                flush=True,
            )
            while arbiter.snapshot()["state"] != ControlState.STOPPED.value:
                time.sleep(0.3)
            return 0

        if args.ui == "tk":
            from collab_os.control_window import ControlWindow

            win = ControlWindow(
                config=config,
                workspace_manager=wm,
                arbiter=arbiter,
                mcp_url=mcp_server.endpoint_url,
            )
            win.run()
            return 0

        try:
            from collab_os.ui.codex_window import run_codex_ui
        except ModuleNotFoundError as exc:
            if (exc.name or "").split(".", 1)[0] not in {"PySide6", "shiboken6"}:
                raise
            print(
                "Codex 控制窗需要 PySide6-Essentials。\n"
                "请安装 UI 依赖（pip install -e '.[dev,ui]'），或使用 collab-os --ui tk。",
                file=sys.stderr,
            )
            return 1

        return run_codex_ui(
            config=config,
            workspace_manager=wm,
            arbiter=arbiter,
            mcp_url=mcp_server.endpoint_url,
            always_on_top=args.always_on_top,
            overlay_enabled=not args.no_overlay,
            shutdown_event=shutdown_event,
        )
    finally:
        try:
            arbiter.emergency_stop("process_exit")
        finally:
            mcp_server.stop()
            if ephemeral_token_dir is not None:
                shutil.rmtree(ephemeral_token_dir, ignore_errors=True)
            signal.signal(signal.SIGINT, previous_int)
            signal.signal(signal.SIGTERM, previous_term)


if __name__ == "__main__":
    raise SystemExit(main())
