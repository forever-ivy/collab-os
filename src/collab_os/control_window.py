"""Tkinter 中文四按钮控制窗：显示状态灯、代次、进程树与结构化事件日志。"""

from __future__ import annotations

import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
from typing import Any

from .arbiter import ControlArbiter
from .executor import GuardedX11Executor
from .models import STATE_LABELS_ZH, ControlState, WorkspaceConfig
from .workspace import WorkspaceManager

_STATE_COLORS: dict[str, tuple[str, str]] = {
    ControlState.IDLE.value: ("#E2E8F0", "#1E293B"),
    ControlState.AGENT_RUNNING.value: ("#DBEAFE", "#1D4ED8"),
    ControlState.HANDOFF_PENDING.value: ("#FEF3C7", "#B45309"),
    ControlState.HUMAN_CONTROL.value: ("#DCFCE7", "#15803D"),
    ControlState.STOPPED.value: ("#FEE2E2", "#B91C1C"),
}

_BUTTON_COLORS: dict[str, dict[str, str]] = {
    "start": {
        "bg": "#0F766E",
        "fg": "#FFFFFF",
        "activebackground": "#115E59",
        "activeforeground": "#FFFFFF",
    },
    "takeover": {
        "bg": "#B45309",
        "fg": "#FFFFFF",
        "activebackground": "#92400E",
        "activeforeground": "#FFFFFF",
    },
    "handback": {
        "bg": "#2563EB",
        "fg": "#FFFFFF",
        "activebackground": "#1D4ED8",
        "activeforeground": "#FFFFFF",
    },
    "stop": {
        "bg": "#DC2626",
        "fg": "#FFFFFF",
        "activebackground": "#B91C1C",
        "activeforeground": "#FFFFFF",
    },
}

_FONT_FAMILY = "Noto Sans CJK SC"


class ControlWindow:
    """首版中文控制窗：严格只保留 启动工作区 / 人工接管 / 交还控制权 / 急停 四个入口。"""

    def __init__(
        self,
        *,
        config: WorkspaceConfig,
        workspace_manager: WorkspaceManager,
        arbiter: ControlArbiter,
        mcp_url: str,
    ) -> None:
        self.config = config
        self.wm = workspace_manager
        self.arbiter = arbiter
        self.mcp_url = mcp_url

        self.root = tk.Tk()
        self.root.title("Linux 虚拟桌面人机协同控制窗")

        screen_w = self.root.winfo_screenwidth()
        self._hidpi = screen_w >= 2000 and self.root.winfo_fpixels("1i") < 140
        self._scale = 1.5 if self._hidpi else 1.0
        if self._hidpi:
            self.root.geometry("1220x1180+90+100")
            self.root.minsize(1100, 900)
        else:
            self.root.geometry("760x600+60+40")
            self.root.minsize(700, 540)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._busy_action = False
        self._last_event_count = 0

        self._build_ui()
        self._schedule_refresh()

    def _f(self, size: int) -> int:
        return int(round(size * self._scale))

    def _px(self, value: int) -> int:
        return int(round(value * self._scale))

    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        style.configure("Treeview", font=(_FONT_FAMILY, self._f(9)), rowheight=self._px(24))
        style.configure("Treeview.Heading", font=(_FONT_FAMILY, self._f(9), "bold"))
        style.configure("TCombobox", font=(_FONT_FAMILY, self._f(10)))

        # 顶部状态灯条
        self.banner_frame = tk.Frame(self.root, bg="#FEE2E2", padx=self._px(12), pady=self._px(10))
        self.banner_frame.pack(fill=tk.X, padx=self._px(10), pady=(self._px(10), self._px(4)))

        self.state_label = tk.Label(
            self.banner_frame,
            text="当前状态：已停止 (STOPPED)",
            font=(_FONT_FAMILY, self._f(13), "bold"),
            bg="#FEE2E2",
            fg="#B91C1C",
            anchor="w",
        )
        self.state_label.pack(fill=tk.X)

        self.rule_label = tk.Label(
            self.banner_frame,
            text="协作边界提示：请等待状态灯变为绿色「人工可操作」后再点击虚拟桌面窗口进行修改。",
            font=(_FONT_FAMILY, self._f(9)),
            bg="#FEE2E2",
            fg="#475569",
            anchor="w",
        )
        self.rule_label.pack(fill=tk.X, pady=(self._px(3), 0))

        # 应用选择与四按钮栏
        ctrl_frame = tk.Frame(self.root, padx=self._px(10), pady=self._px(6))
        ctrl_frame.pack(fill=tk.X)

        tk.Label(ctrl_frame, text="任务应用：", font=(_FONT_FAMILY, self._f(10))).pack(side=tk.LEFT)
        self.app_var = tk.StringVar(value=self.config.app_preset)
        app_combo = ttk.Combobox(
            ctrl_frame,
            textvariable=self.app_var,
            values=["mousepad", "firefox"],
            state="readonly",
            font=(_FONT_FAMILY, self._f(10)),
            width=11,
        )
        app_combo.pack(side=tk.LEFT, padx=(4, 12))

        self.btn_start = tk.Button(
            ctrl_frame,
            text="启动工作区",
            width=11,
            font=(_FONT_FAMILY, self._f(10), "bold"),
            **_BUTTON_COLORS["start"],
            command=self._on_start_clicked,
        )
        self.btn_start.pack(side=tk.LEFT, padx=4)

        self.btn_takeover = tk.Button(
            ctrl_frame,
            text="人工接管",
            width=11,
            font=(_FONT_FAMILY, self._f(10), "bold"),
            **_BUTTON_COLORS["takeover"],
            command=self._on_takeover_clicked,
        )
        self.btn_takeover.pack(side=tk.LEFT, padx=4)

        self.btn_handback = tk.Button(
            ctrl_frame,
            text="交还控制权",
            width=11,
            font=(_FONT_FAMILY, self._f(10), "bold"),
            **_BUTTON_COLORS["handback"],
            command=self._on_handback_clicked,
        )
        self.btn_handback.pack(side=tk.LEFT, padx=4)

        self.btn_stop = tk.Button(
            ctrl_frame,
            text="急停",
            width=9,
            font=(_FONT_FAMILY, self._f(10), "bold"),
            **_BUTTON_COLORS["stop"],
            command=self._on_stop_clicked,
        )
        self.btn_stop.pack(side=tk.LEFT, padx=4)

        # 状态遥测区
        info_frame = tk.LabelFrame(
            self.root,
            text="共享状态账本与 MCP 接入信息",
            font=(_FONT_FAMILY, self._f(9), "bold"),
            padx=self._px(10),
            pady=self._px(6),
        )
        info_frame.pack(fill=tk.X, padx=self._px(10), pady=self._px(4))

        self.info_vars: dict[str, tk.StringVar] = {}
        fields = [
            ("workspace_id", "工作区 ID"),
            ("display", "显示号"),
            ("generation", "当前代次"),
            ("latest_view_id", "最新 view_id"),
            ("must_observe", "需先 observe"),
            ("inflight_op_id", "在途短动作"),
            ("last_reject_reason", "最近拒绝原因"),
            ("mcp_url", "本机 MCP 地址"),
        ]
        for idx, (key, title) in enumerate(fields):
            row, col = divmod(idx, 2)
            tk.Label(info_frame, text=f"{title}：", font=(_FONT_FAMILY, self._f(9)), width=14, anchor="e").grid(
                row=row, column=col * 2, sticky="e", padx=(8 if col else 0, 0), pady=2
            )
            var = tk.StringVar(value="-")
            self.info_vars[key] = var
            tk.Label(info_frame, textvariable=var, font=("DejaVu Sans Mono", self._f(9)), anchor="w", width=25).grid(
                row=row, column=col * 2 + 1, sticky="w", padx=(2, 8), pady=2
            )
        self.info_vars["mcp_url"].set(self.mcp_url)

        # 受管进程树区
        proc_frame = tk.LabelFrame(
            self.root,
            text="受管进程组（PID / PPID / PGID / 状态）",
            font=(_FONT_FAMILY, self._f(9), "bold"),
            padx=self._px(8),
            pady=self._px(4),
        )
        proc_frame.pack(fill=tk.X, padx=self._px(10), pady=self._px(4))

        self.proc_tree = ttk.Treeview(
            proc_frame,
            columns=("role", "pid", "ppid", "pgid", "status"),
            show="headings",
            height=4,
        )
        for col_id, col_name, col_w in (
            ("role", "角色", self._px(120)),
            ("pid", "PID", self._px(90)),
            ("ppid", "PPID", self._px(90)),
            ("pgid", "PGID", self._px(90)),
            ("status", "状态 / 退出码", self._px(170)),
        ):
            self.proc_tree.heading(col_id, text=col_name)
            self.proc_tree.column(col_id, width=col_w, anchor="center")
        self.proc_tree.pack(fill=tk.X)

        # 结构化事件日志区
        log_frame = tk.LabelFrame(
            self.root,
            text="实时状态转移与拦截日志",
            font=(_FONT_FAMILY, self._f(9), "bold"),
            padx=self._px(8),
            pady=self._px(4),
        )
        log_frame.pack(fill=tk.BOTH, expand=True, padx=self._px(10), pady=(self._px(4), self._px(10)))

        self.log_text = scrolledtext.ScrolledText(
            log_frame,
            font=("DejaVu Sans Mono", self._f(9)),
            height=10,
            state=tk.DISABLED,
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _run_async(self, fn: Any, on_error_title: str = "操作失败") -> None:
        """在后台线程执行阻塞操作，防止阻塞 Tkinter 主事件循环。"""
        def _worker() -> None:
            try:
                fn()
            except Exception as exc:
                self.root.after(0, lambda: messagebox.showerror(on_error_title, str(exc)))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_start_clicked(self) -> None:
        preset = self.app_var.get()

        def _do_start() -> None:
            handle = self.wm.start_workspace(app_preset=preset, app_url=self.config.app_url)
            executor = GuardedX11Executor(handle.display_str, handle.xauth_path)
            resp = self.arbiter.attach_workspace(
                handle.workspace_id,
                executor,
                display_str=handle.display_str,
            )
            if not resp.ok:
                executor.close()
                self.wm.stop_all("attach_failed")
                raise RuntimeError(resp.message)

        self._run_async(_do_start, "启动工作区失败")

    def _on_takeover_clicked(self) -> None:
        self._run_async(lambda: self.arbiter.request_takeover("ui_button"), "人工接管失败")

    def _on_handback_clicked(self) -> None:
        self._run_async(lambda: self.arbiter.handback(), "交还控制权失败")

    def _on_stop_clicked(self) -> None:
        self._run_async(lambda: self.arbiter.emergency_stop("ui_stop"), "急停失败")

    def _on_close(self) -> None:
        try:
            self.arbiter.emergency_stop("window_closed")
        finally:
            self.root.destroy()

    def _schedule_refresh(self) -> None:
        self._refresh_view()
        self.root.after(150, self._schedule_refresh)

    def _refresh_view(self) -> None:
        snap = self.arbiter.snapshot()
        state_val = snap["state"]
        state_enum = ControlState(state_val)
        zh_label = STATE_LABELS_ZH.get(state_enum, state_val)
        bg, fg = _STATE_COLORS.get(state_val, ("#E2E8F0", "#1E293B"))

        self.banner_frame.configure(bg=bg)
        self.state_label.configure(
            text=f"当前状态：{zh_label} ({state_val})",
            bg=bg,
            fg=fg,
        )
        self.rule_label.configure(bg=bg)

        self.info_vars["workspace_id"].set(snap["workspace_id"] or "-")
        self.info_vars["display"].set(snap["display"] or "-")
        self.info_vars["generation"].set(str(snap["generation"]))
        self.info_vars["latest_view_id"].set(
            f"{snap['latest_view_id'] or '-'} ({'已消费' if snap['view_consumed'] else '可用'})"
            if snap["latest_view_id"]
            else "-"
        )
        self.info_vars["must_observe"].set("是" if snap["must_observe"] else "否")
        self.info_vars["inflight_op_id"].set(snap["inflight_op_id"] or "无")
        self.info_vars["last_reject_reason"].set(snap["last_reject_reason"] or "无")

        # 刷新按钮可用状态
        self.btn_start.configure(state=tk.NORMAL if state_enum == ControlState.STOPPED else tk.DISABLED)
        self.btn_takeover.configure(
            state=tk.NORMAL if state_enum in (ControlState.IDLE, ControlState.AGENT_RUNNING) else tk.DISABLED
        )
        self.btn_handback.configure(
            state=tk.NORMAL if state_enum == ControlState.HUMAN_CONTROL else tk.DISABLED
        )
        self.btn_stop.configure(state=tk.NORMAL if state_enum != ControlState.STOPPED else tk.DISABLED)

        # 刷新进程树表格
        for item in self.proc_tree.get_children():
            self.proc_tree.delete(item)
        for rec in self.wm.process_tree():
            status_str = "运行中" if rec.alive else f"已退出 (rc={rec.exit_status})"
            self.proc_tree.insert("", tk.END, values=(rec.role, rec.pid, rec.ppid, rec.pgid, status_str))

        # 增量刷新日志
        events = self.arbiter.recent_events(limit=120)
        if len(events) != self._last_event_count:
            self._last_event_count = len(events)
            self.log_text.configure(state=tk.NORMAL)
            self.log_text.delete("1.0", tk.END)
            for ev in events:
                line = (
                    f"[{ev.monotonic_ts:10.3f}] gen={ev.generation} {ev.state:<15} "
                    f"{ev.event:<22} code={ev.code:<18} view={ev.view_id or '-':<10} {ev.detail}\n"
                )
                self.log_text.insert(tk.END, line)
            self.log_text.see(tk.END)
            self.log_text.configure(state=tk.DISABLED)

    def run(self) -> None:
        self.root.mainloop()
