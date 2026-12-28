# Linux 虚拟桌面人机协同与控制权管理系统（`collab_os`）

燕山大学 2024 级《操作系统课程设计》项目（小组：`Sleep is all u need`，成员：刘轩、杨欢）。

## 运行环境要求

- **操作系统**：Ubuntu 24.04 LTS Desktop（**必须使用 Xorg / X11**，非 Wayland）
- **系统依赖**：`xserver-xephyr`、`openbox`、`xauth`、`xdotool`、`xclip`、`dbus-x11`、`mousepad`、`python3`（3.12）、`python3-venv`、`python3-tk`、`fonts-noto-cjk`、`ibus-libpinyin`
- **Agent 入口**：Node.js `v24.24.0` + `@deepseek-ai/dsh@0.3.0-rc.5`

## 快速启动

```bash
# 1. 创建虚拟环境并安装依赖
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# 2. 启动中文四按钮控制窗 + 本机回环 MCP 服务（127.0.0.1:18765/mcp）
collab-os

# 3. 另开终端，挂载 DSH 0.3.0-rc.5 原生 MCP 客户端
dsh web --patch dsh/collab_os.patch.yml
```

## 测试与验收命令

```bash
# 离线并发、竞态与本机 MCP 协议单测（无需 API 额度）
.venv/bin/pytest -v

# Ubuntu 24.04 Xorg 实机 E1–E4 实验脚本（输出结构化 JSONL 与汇总表）
.venv/bin/python scripts/run_experiments.py --all --output-dir ./eval_logs

# 按当前客体架构（aarch64 / x86_64）打包独立目录式运行包
bash scripts/build_bundle.sh
```

## 安全与设计边界

- 首版采用**按钮协作接管**：控制程序严格约束经 MCP 进入的所有 Agent 输入；人工在点击「人工接管」且状态灯变为绿色「人工可操作」前直接点击 Xephyr 窗口，属于协作规则之外的物理误触边界。
- 执行器严格绑定虚拟工作区 `DISPLAY` 与临时 `XAUTHORITY`，工作区退出或不可达时直接报错停机（Fail-Closed），绝不回退主桌面。
- 一次性 `view_id` 与单调 `generation` 栅栏拦截重放与跨交接迟到动作；模型重新 `observe` 后基于新画面主动做错，单独记录为模型任务失败。
