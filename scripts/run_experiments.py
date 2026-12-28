#!/usr/bin/env python3
"""Ubuntu 24.04 Xorg 实机自动化验收实验脚本（E1 / E2 / E3 / E4）。

严格将离线/脚本驱动结果标记为 driver="ubuntu_script_driver"，与真实大模型 E5 分开记录。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from collab_os.arbiter import ControlArbiter
from collab_os.executor import GuardedX11Executor
from collab_os.models import ControlState, ErrorCode, WorkspaceConfig
from collab_os.workspace import WorkspaceManager


def _save_mousepad(display_str: str, xauth_path: str | None) -> None:
    env = {
        "DISPLAY": display_str,
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    if xauth_path:
        env["XAUTHORITY"] = xauth_path
    subprocess.run(
        ["xdotool", "key", "--clearmodifiers", "ctrl+s"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=3,
        check=False,
    )
    time.sleep(0.35)


def _host_mousepad_env() -> dict[str, str]:
    env = os.environ.copy()
    if not env.get("DISPLAY"):
        raise RuntimeError("未检测到主桌面 DISPLAY，请在 Ubuntu Xorg 桌面会话下运行实机实验")
    return env


def run_e1_isolation(out_dir: Path, rounds: int = 10) -> dict[str, object]:
    """E1：主桌面写 A 标记、任务窗口写 B 标记，连续 10 轮逐字核对串写 0 次。"""
    tmp_dir = Path(tempfile.mkdtemp(prefix="collab_os_e1_"))
    host_file = tmp_dir / "host_A.txt"
    ws_file = tmp_dir / "ws_B.txt"
    host_file.write_text("", encoding="utf-8")
    ws_file.write_text("", encoding="utf-8")

    host_env = _host_mousepad_env()
    host_display = host_env["DISPLAY"]
    host_xauth = host_env.get("XAUTHORITY")

    cfg = WorkspaceConfig(
        app_preset="mousepad",
        mousepad_file=str(ws_file),
        log_path=str(out_dir / "e1_events.jsonl"),
    )
    wm = WorkspaceManager(config=cfg)
    arbiter = ControlArbiter(
        driver_label="ubuntu_script_driver",
        trial_label="E1_isolation",
        log_path=cfg.log_path,
        on_emergency_stop=wm.stop_all,
    )
    wm._on_xephyr_exit = arbiter.emergency_stop

    host_proc = subprocess.Popen(
        ["mousepad", "--disable-server", str(host_file)],
        env=host_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        time.sleep(1.5)
        host_win_res = subprocess.run(
            ["xdotool", "search", "--pid", str(host_proc.pid)],
            env=host_env,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        host_wins = [w.strip() for w in host_win_res.stdout.splitlines() if w.strip()]
        assert host_wins, "主桌面 Mousepad 窗口未就绪"
        host_win_id = host_wins[-1]

        handle = wm.start_workspace(app_preset="mousepad")
        executor = GuardedX11Executor(handle.display_str, handle.xauth_path)
        assert arbiter.attach_workspace(handle.workspace_id, executor, display_str=handle.display_str).ok
        proc_tree_snapshot = [p.to_dict() for p in wm.process_tree()]

        # 点击工作区 Mousepad 正文中央确保光标聚焦
        _, obs0 = arbiter.observe("e1_focus")
        assert obs0 is not None
        assert arbiter.click(obs0.view_id, obs0.width // 2, obs0.height // 2, generation=obs0.generation).ok

        # 预先激活主桌面 Mousepad 并稳定焦点
        subprocess.run(
            ["xdotool", "windowactivate", "--sync", host_win_id],
            env=host_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        time.sleep(0.3)

        expected_a: list[str] = []
        expected_b: list[str] = []

        for r in range(1, rounds + 1):
            marker_a = f"HOST_A_{r:02d}"
            marker_b = f"WS_B_{r:02d}_中文"
            expected_a.append(marker_a)
            expected_b.append(marker_b)

            # 同步激活主桌面 Mousepad 并输入 A 标记，同时 Agent 往 :99 输入 B 标记
            def _write_host() -> None:
                subprocess.run(
                    ["xdotool", "windowactivate", "--sync", host_win_id],
                    env=host_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    check=False,
                )
                time.sleep(0.15)
                subprocess.run(
                    ["xdotool", "type", "--clearmodifiers", "--delay", "12", "--", marker_a],
                    env=host_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=4,
                    check=False,
                )
                subprocess.run(
                    ["xdotool", "key", "--clearmodifiers", "Return"],
                    env=host_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    check=False,
                )

            t_host = threading.Thread(target=_write_host)
            t_host.start()

            obs_r, obs = arbiter.observe(f"e1_round_{r}")
            assert obs_r.ok and obs is not None
            assert arbiter.type_text(obs.view_id, marker_b, generation=obs.generation).ok
            obs_r2, obs2 = arbiter.observe(f"e1_round_{r}_nl")
            assert obs_r2.ok and obs2 is not None
            assert arbiter.press(obs2.view_id, "Enter", generation=obs2.generation).ok

            t_host.join(timeout=6.0)

        # 保存两边文件并逐字核对
        subprocess.run(
            ["xdotool", "windowactivate", "--sync", host_win_id],
            env=host_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        _save_mousepad(host_display, host_xauth)
        _save_mousepad(handle.display_str, handle.xauth_path)

        host_text = host_file.read_text(encoding="utf-8")
        ws_text = ws_file.read_text(encoding="utf-8")

        cross_a_in_ws = [m for m in expected_a if m in ws_text]
        cross_b_in_host = [m for m in expected_b if m in host_text]
        missing_a = [m for m in expected_a if m not in host_text]
        missing_b = [m for m in expected_b if m not in ws_text]

        # 检查是否残留 xclip 进程
        xclip_left = subprocess.run(["pgrep", "-x", "xclip"], capture_output=True, text=True, check=False).stdout.strip()

        arbiter.emergency_stop("e1_done")
        passed = (
            len(cross_a_in_ws) == 0
            and len(cross_b_in_host) == 0
            and len(missing_a) == 0
            and len(missing_b) == 0
            and xclip_left == ""
            and len(wm.last_residual_pids) == 0
        )
        return {
            "id": "E1",
            "name": "多进程与输入隔离（10 轮并发输入）",
            "pass": passed,
            "host_display": host_display,
            "workspace_display": handle.display_str,
            "host_mousepad_pid": host_proc.pid,
            "workspace_process_tree": proc_tree_snapshot,
            "rounds": rounds,
            "cross_write_count": len(cross_a_in_ws) + len(cross_b_in_host),
            "missing_a": missing_a,
            "missing_b": missing_b,
            "xclip_leftover": xclip_left,
            "residual_pids": wm.last_residual_pids,
        }
    finally:
        arbiter.emergency_stop("e1_cleanup")
        try:
            os.killpg(host_proc.pid, signal.SIGTERM)
            host_proc.wait(timeout=2)
        except Exception:
            try:
                os.killpg(host_proc.pid, signal.SIGKILL)
            except Exception:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def run_e2_e3_handoff_and_stale(out_dir: Path) -> tuple[dict[str, object], dict[str, object]]:
    """E2（接管等待与人工态 20 次拦截）+ E3（实机“上午变下午”重放与迟到动作拦截）。"""
    tmp_dir = Path(tempfile.mkdtemp(prefix="collab_os_e23_"))
    ws_file = tmp_dir / "relay.txt"
    ws_file.write_text("", encoding="utf-8")

    cfg = WorkspaceConfig(
        app_preset="mousepad",
        mousepad_file=str(ws_file),
        log_path=str(out_dir / "e2_e3_events.jsonl"),
    )
    wm = WorkspaceManager(config=cfg)
    arbiter = ControlArbiter(
        driver_label="ubuntu_script_driver",
        trial_label="E2_E3_live",
        log_path=cfg.log_path,
        on_emergency_stop=wm.stop_all,
    )
    wm._on_xephyr_exit = arbiter.emergency_stop

    try:
        handle = wm.start_workspace(app_preset="mousepad")
        executor = GuardedX11Executor(handle.display_str, handle.xauth_path)
        assert arbiter.attach_workspace(handle.workspace_id, executor, display_str=handle.display_str).ok

        # 聚焦正文中央
        _, obs0 = arbiter.observe("e3_focus")
        assert obs0 is not None
        assert arbiter.click(obs0.view_id, obs0.width // 2, obs0.height // 2, generation=obs0.generation).ok

        # 1. Agent 初始写入“周五上午”
        _, obs1 = arbiter.observe("e3_write_morning")
        assert obs1 is not None
        assert arbiter.type_text(obs1.view_id, "周五上午", generation=obs1.generation).ok

        # 2. 重放已消费 view_id → 必须 STALE_VIEW
        replay_resp = arbiter.type_text(obs1.view_id, "重放写入", generation=obs1.generation)

        # 3. 再次观察并缓存旧令牌 (stale_vid, stale_gen)，作为交还后的迟到请求
        _, obs_saved = arbiter.observe("e3_save_stale")
        assert obs_saved is not None
        stale_vid, stale_gen = obs_saved.view_id, obs_saved.generation

        # 4. E2：点击接管 + 重复点击接管幂等 + 人工状态连发 20 条 Agent 请求全拒绝
        tk1 = arbiter.request_takeover("e2_takeover")
        tk2 = arbiter.request_takeover("e2_duplicate")
        blocked_20 = 0
        for i in range(20):
            r = arbiter.type_text(stale_vid, f"越权{i}", generation=tk1.generation)
            if not r.ok and r.code == ErrorCode.HUMAN_IN_CONTROL:
                blocked_20 += 1

        # 5. 模拟人工在 HUMAN_CONTROL 状态下直接向 :99 窗口修改：“周五上午” → “周五下午”
        ws_env = {
            "DISPLAY": handle.display_str,
            "XAUTHORITY": handle.xauth_path,
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        subprocess.run(["xdotool", "key", "--clearmodifiers", "ctrl+a", "BackSpace"], env=ws_env, check=False, timeout=3)
        time.sleep(0.15)
        executor.run_type_text("周五下午")
        time.sleep(0.15)

        # 6. 点击交还控制权
        hb = arbiter.handback()

        # 7. E3：投递交接前缓存的旧令牌试图覆盖人工修改 → 必须 STALE_GENERATION
        late_resp = arbiter.type_text(stale_vid, "迟到覆盖", generation=stale_gen)

        # 8. Agent 遵守规则重新 observe，换行并写入“待确认”
        _, obs_new1 = arbiter.observe("e3_after_handback")
        assert obs_new1 is not None
        assert arbiter.press(obs_new1.view_id, "Enter", generation=obs_new1.generation).ok

        _, obs_new2 = arbiter.observe("e3_second_line")
        assert obs_new2 is not None
        assert arbiter.type_text(obs_new2.view_id, "待确认", generation=obs_new2.generation).ok

        # 保存截图作为实机证据，并保存正文文件核对文字
        _, obs_final = arbiter.observe("e3_final_capture")
        if obs_final is not None:
            (out_dir / "e3_final_workspace.png").write_bytes(obs_final.png_bytes)

        _save_mousepad(handle.display_str, handle.xauth_path)
        final_text = ws_file.read_text(encoding="utf-8")

        arbiter.emergency_stop("e2_e3_done")

        e2 = {
            "id": "E2",
            "name": "互斥接管与人工态 20 次请求拦截",
            "pass": (
                tk1.ok
                and tk1.state == ControlState.HUMAN_CONTROL
                and tk2.ok
                and tk2.state == ControlState.HUMAN_CONTROL
                and blocked_20 == 20
            ),
            "takeover_state": tk1.state.value,
            "duplicate_takeover_ok": tk2.ok,
            "human_mode_rejected": f"{blocked_20}/20",
        }
        e3 = {
            "id": "E3",
            "name": "实机“上午变下午”迟到与重放拦截",
            "pass": (
                not replay_resp.ok
                and replay_resp.code == ErrorCode.STALE_VIEW
                and hb.ok
                and not late_resp.ok
                and late_resp.code == ErrorCode.STALE_GENERATION
                and "周五下午" in final_text
                and "待确认" in final_text
                and "重放写入" not in final_text
                and "迟到覆盖" not in final_text
                and "越权" not in final_text
            ),
            "replay_code": replay_resp.code.value,
            "late_code": late_resp.code.value,
            "actual_text": final_text.strip(),
            "residual_pids": wm.last_residual_pids,
        }
        return e2, e3
    finally:
        arbiter.emergency_stop("e2_e3_cleanup")
        shutil.rmtree(tmp_dir, ignore_errors=True)


def run_e4_stop_and_crash_recovery(out_dir: Path) -> dict[str, object]:
    """E4：急停回收、强杀 Xephyr 异常退出自动监视回收与工作区重建重启。"""
    cfg = WorkspaceConfig(
        app_preset="mousepad",
        log_path=str(out_dir / "e4_events.jsonl"),
    )
    wm = WorkspaceManager(config=cfg)
    arbiter = ControlArbiter(
        driver_label="ubuntu_script_driver",
        trial_label="E4_recovery",
        log_path=cfg.log_path,
        on_emergency_stop=wm.stop_all,
    )
    wm._on_xephyr_exit = arbiter.emergency_stop

    try:
        # 第 1 轮：正常启动 → 急停回收
        h1 = wm.start_workspace(app_preset="mousepad")
        ex1 = GuardedX11Executor(h1.display_str, h1.xauth_path)
        assert arbiter.attach_workspace(h1.workspace_id, ex1, display_str=h1.display_str).ok
        _, obs1 = arbiter.observe("e4_round1")
        assert obs1 is not None

        stop1 = arbiter.emergency_stop("e4_manual_stop")
        res1 = wm.last_residual_pids
        after_stop_call = arbiter.click(obs1.view_id, 50, 50, generation=obs1.generation)

        # 第 2 轮：重建工作区 → 强杀 Xephyr 模拟意外关窗/崩溃 → 监视线程自动触发急停与全量回收
        h2 = wm.start_workspace(app_preset="mousepad")
        ex2 = GuardedX11Executor(h2.display_str, h2.xauth_path)
        assert arbiter.attach_workspace(h2.workspace_id, ex2, display_str=h2.display_str).ok
        _, obs2 = arbiter.observe("e4_round2")
        assert obs2 is not None

        xephyr_rec = next(p for p in wm.process_tree() if p.role == "xephyr")
        os.kill(xephyr_rec.pid, signal.SIGKILL)

        deadline = time.monotonic() + 5.0
        while arbiter.snapshot()["state"] != ControlState.STOPPED.value and time.monotonic() < deadline:
            time.sleep(0.1)
        # 稍等锁外清理完成
        time.sleep(0.5)
        crash_snap = arbiter.snapshot()
        res2 = wm.last_residual_pids
        after_crash_call = arbiter.observe("after_crash")[0]

        # 第 3 轮：异常退出后能否干净重启并继续观察
        h3 = wm.start_workspace(app_preset="mousepad")
        ex3 = GuardedX11Executor(h3.display_str, h3.xauth_path)
        assert arbiter.attach_workspace(h3.workspace_id, ex3, display_str=h3.display_str).ok
        obs3_resp, obs3 = arbiter.observe("e4_round3_restart")
        arbiter.emergency_stop("e4_final_cleanup")
        res3 = wm.last_residual_pids

        passed = (
            stop1.state == ControlState.STOPPED
            and len(res1) == 0
            and after_stop_call.code == ErrorCode.STOPPED
            and crash_snap["state"] == ControlState.STOPPED.value
            and crash_snap["stop_reason"] == "xephyr_exited"
            and len(res2) == 0
            and after_crash_call.code == ErrorCode.STOPPED
            and h3.workspace_id != h2.workspace_id
            and obs3_resp.ok
            and obs3 is not None
            and len(res3) == 0
        )
        return {
            "id": "E4",
            "name": "急停回收、Xephyr 异常退出自动监视与重启",
            "pass": passed,
            "round1_residual_pids": res1,
            "after_stop_code": after_stop_call.code.value,
            "crash_stop_reason": crash_snap["stop_reason"],
            "round2_residual_pids": res2,
            "after_crash_code": after_crash_call.code.value,
            "round3_workspace_id": h3.workspace_id,
            "round3_restart_ok": obs3_resp.ok,
            "round3_residual_pids": res3,
        }
    finally:
        arbiter.emergency_stop("e4_cleanup")


def main() -> int:
    parser = argparse.ArgumentParser(description="Ubuntu 24.04 Xorg 实机验收脚本（E1–E4）")
    parser.add_argument("--all", action="store_true", help="运行 E1–E4 全部实机实验")
    parser.add_argument("--rounds", type=int, default=10, help="E1 并发隔离测试轮数")
    parser.add_argument("--output-dir", default="./eval_logs", help="日志与证据输出目录")
    args = parser.parse_args()

    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    results = []
    print("[1/3] 运行 E1：主桌面与 :99 虚拟工作区 10 轮并发输入隔离...", flush=True)
    results.append(run_e1_isolation(out_dir, rounds=args.rounds))

    print("[2/3] 运行 E2 & E3：人工接管、20 次拦截与“上午变下午”迟到/重放对照...", flush=True)
    e2, e3 = run_e2_e3_handoff_and_stale(out_dir)
    results.extend([e2, e3])

    print("[3/3] 运行 E4：急停回收、Xephyr 异常退出自动监视与工作区重启...", flush=True)
    results.append(run_e4_stop_and_crash_recovery(out_dir))

    summary_path = out_dir / "summary.json"
    summary_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    md_lines = [
        "# Ubuntu 24.04 Xorg 实机自动化实验汇总（E1–E4）",
        "",
        "驱动类型：`ubuntu_script_driver`（与 E5 真实大模型结果分开记录）",
        "",
        "| 编号 | 实验项 | 结果 | 关键证据 |",
        "| --- | --- | --- | --- |",
    ]
    all_pass = True
    for r in results:
        ok = bool(r["pass"])
        all_pass = all_pass and ok
        badge = "PASS" if ok else "FAIL"
        brief = json.dumps(
            {k: v for k, v in r.items() if k not in ("id", "name", "pass", "workspace_process_tree")},
            ensure_ascii=False,
        )
        md_lines.append(f"| {r['id']} | {r['name']} | **{badge}** | `{brief}` |")
    (out_dir / "summary.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if all_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())
