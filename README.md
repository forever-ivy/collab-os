# Linux 虚拟桌面人机协同与控制权管理系统（`collab_os`）

燕山大学 2024 级《操作系统课程设计》项目（小组：`Sleep is all u need`，成员：刘轩、杨欢）。

## 运行环境要求

- **操作系统**：Ubuntu 24.04 LTS Desktop（**必须使用 Xorg / X11**，非 Wayland）
- **系统依赖**：`xserver-xephyr`、`openbox`、`xauth`、`xdotool`、`xclip`、`dbus-x11`、`mousepad`、`python3`（3.12）、`python3-venv`、`python3-tk`、`fonts-noto-cjk`、`ibus-libpinyin`
- **Codex 小窗**需要 Qt 的 XCB 运行库（含 `libxcb-cursor0`）。建议安装 `x11-utils` 以探测实际桌面尺寸，安装 `ibus` 和 `ibus-gtk3` 以支持人工中文输入。
- **Agent 入口**：Node.js `v24.24.0` + `@deepseek-ai/dsh@0.3.0-rc.5`

## 快速启动

```bash
# 1. 创建虚拟环境并安装依赖
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,ui]"

# 2. 启动默认 Codex 小窗和本机回环 MCP 服务（127.0.0.1:18765/mcp）
collab-os

# 3. 另开终端，挂载 DSH 0.3.0-rc.5 原生 MCP 客户端
dsh web --patch dsh/collab_os.patch.yml
```

## 控制窗与降级

- `collab-os --ui codex` 将 Xephyr 嵌入小窗。点击画面发起接管，等状态变为「你已接管控制权」再操作。交还后智能体须重新观察。
- `--always-on-top` 启动时置顶。`--no-overlay` 关闭透明动画，仍保留输入门禁、接管、急停和事件抽屉。
- `--ruler` 在 `observe` 返回给 MCP 的截图副本上叠加 100px 轻量坐标标尺与淡网格（不影响真实桌面与分辨率映射），提升视觉模型首次点击命中率。
- `collab-os --ui tk` 使用原有 Tk 控制窗和独立 Xephyr。只用 Tk、`--headless`、`--self-test` 或运行后端测试时，可用 `pip install -e '.[dev]'` 省去 Qt。打包需要 `.[dev,ui]`。
- 嵌入模式优先在独立 D-Bus 会话启动工作区 IBus。人工拼音输入需在 Xorg 中验证候选窗、选词和 Esc 取消，智能体的中文粘贴走独立的 xclip 路径。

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

- Codex 模式的首次点击只请求接管，等待交接时继续阻挡物理输入。Tk 和无头模式的独立 Xephyr 需人工遵守接管规则，避免在智能体操作期间直接输入。
- 执行器严格绑定虚拟工作区 `DISPLAY` 与临时 `XAUTHORITY`，工作区退出或不可达时直接报错停机（Fail-Closed），绝不回退主桌面。
- 一次性 `view_id` 与单调 `generation` 栅栏拦截重放与跨交接迟到动作；模型重新 `observe` 后基于新画面主动做错，单独记录为模型任务失败。
