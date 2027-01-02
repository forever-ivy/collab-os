"""核心数据模型、错误码、白名单按键与结构化事件定义。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any

MCP_TOKEN_ENV_VAR = "COLLAB_OS_MCP_TOKEN"


class ControlState(str, Enum):
    """控制权状态机的五个标准状态。"""

    IDLE = "IDLE"
    AGENT_RUNNING = "AGENT_RUNNING"
    HANDOFF_PENDING = "HANDOFF_PENDING"
    HUMAN_CONTROL = "HUMAN_CONTROL"
    STOPPED = "STOPPED"


STATE_LABELS_ZH: dict[ControlState, str] = {
    ControlState.IDLE: "就绪（等待首次 observe）",
    ControlState.AGENT_RUNNING: "智能体运行中",
    ControlState.HANDOFF_PENDING: "正在交接（等待在途短动作收尾）",
    ControlState.HUMAN_CONTROL: "人工可操作",
    ControlState.STOPPED: "已停止",
}


class ErrorCode(str, Enum):
    """统一返回码。"""

    OK = "OK"
    STOPPED = "STOPPED"
    HUMAN_IN_CONTROL = "HUMAN_IN_CONTROL"
    STALE_VIEW = "STALE_VIEW"
    STALE_GENERATION = "STALE_GENERATION"
    MUST_OBSERVE = "MUST_OBSERVE"
    BUSY = "BUSY"
    INVALID_STATE = "INVALID_STATE"
    INVALID_INPUT = "INVALID_INPUT"
    TEXT_TOO_LONG = "TEXT_TOO_LONG"
    DISPLAY_UNAVAILABLE = "DISPLAY_UNAVAILABLE"
    HANDOFF_TIMEOUT = "HANDOFF_TIMEOUT"
    INTERNAL_ERROR = "INTERNAL_ERROR"


# 首版仅放行安全单键，明确屏蔽关闭窗口、切换桌面等危险组合键。
# 映射值格式：(X11 KeySym 名称, xdotool 按键名)
ALLOWED_KEYS: dict[str, tuple[str, str]] = {
    "enter": ("Return", "Return"),
    "return": ("Return", "Return"),
    "tab": ("Tab", "Tab"),
    "esc": ("Escape", "Escape"),
    "escape": ("Escape", "Escape"),
    "backspace": ("BackSpace", "BackSpace"),
    "delete": ("Delete", "Delete"),
    "del": ("Delete", "Delete"),
    "left": ("Left", "Left"),
    "right": ("Right", "Right"),
    "up": ("Up", "Up"),
    "down": ("Down", "Down"),
    "home": ("Home", "Home"),
    "end": ("End", "End"),
    "page_up": ("Page_Up", "Page_Up"),
    "pageup": ("Page_Up", "Page_Up"),
    "page_down": ("Page_Down", "Page_Down"),
    "pagedown": ("Page_Down", "Page_Down"),
    "space": ("space", "space"),
}


def normalize_key(key: str) -> tuple[str, str] | None:
    """校验并归一化按键名；拒绝任何组合键或非白名单键。"""
    if not isinstance(key, str):
        return None
    cleaned = key.strip()
    if not cleaned or "+" in cleaned or " " in cleaned:
        return None
    return ALLOWED_KEYS.get(cleaned.lower())


def validate_short_text(text: Any, max_len: int = 80) -> tuple[ErrorCode | None, str]:
    """校验 type_text 的短文本约束：拒绝空串、超长、换行和控制字符。"""
    if not isinstance(text, str):
        return ErrorCode.INVALID_INPUT, "text 必须是字符串"
    if len(text) == 0:
        return ErrorCode.INVALID_INPUT, "text 不能为空"
    if len(text) > max_len:
        return ErrorCode.TEXT_TOO_LONG, f"文本长度 {len(text)} 超过上限 {max_len}，请分步输入并重新 observe"
    for ch in text:
        code = ord(ch)
        if ch in ("\n", "\r", "\t") or code < 32 or code == 127:
            return ErrorCode.TEXT_TOO_LONG, "type_text 不允许包含换行、制表符或控制字符，请改用 press 工具"
    return None, ""


@dataclass(slots=True)
class WorkspaceConfig:
    """单个虚拟工作区与控制服务配置。"""

    screen_width: int = 1024
    screen_height: int = 680
    app_preset: str = "mousepad"  # "mousepad" | "firefox"
    app_url: str = "https://excel.cloud.microsoft"
    mousepad_file: str | None = None
    display_start: int = 99
    max_text_len: int = 80
    handoff_timeout_sec: float = 2.0
    startup_timeout_sec: float = 10.0
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 18765
    mcp_token_file: str | None = None
    log_path: str | None = None
    observe_ruler: bool = False


@dataclass(slots=True)
class ProcessRecord:
    """工作区受管进程的进程树信息。"""

    role: str
    pid: int
    ppid: int
    pgid: int
    cmd: str
    alive: bool = True
    exit_status: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class Observation:
    """一次成功 observe 产出的截图与元数据。"""

    workspace_id: str
    generation: int
    view_id: str
    width: int
    height: int
    png_bytes: bytes


@dataclass(slots=True)
class ToolResponse:
    """所有工具与控制接口的统一响应外层结构。"""

    ok: bool
    code: ErrorCode
    state: ControlState
    generation: int
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code.value,
            "state": self.state.value,
            "generation": self.generation,
            "message": self.message,
            "data": self.data,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


@dataclass(slots=True)
class EventRecord:
    """结构化审计日志字段，与验收记录要求一一对应。"""

    trial: str
    driver: str
    workspace_id: str
    pid: int
    generation: int
    view_id: str
    event: str
    monotonic_ts: float
    code: str
    state: str
    actual_text: str = ""
    exit_status: int | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class UiEvent:
    """按仲裁器内的状态变更顺序发布，独立于完整审计记录。"""

    seq: int
    monotonic_ts: float
    workspace_id: str
    generation: int
    state: str
    event: str
    code: str

    action: str = ""
    phase: str = ""
    op_id: str = ""
    view_id: str = ""

    x: int | None = None
    y: int | None = None
    width: int | None = None
    height: int | None = None

    text_preview: str = ""
    text_length: int | None = None
    key: str = ""

    request_generation: int | None = None
    action_generation: int | None = None
    reason: str = ""
    message: str = ""


@dataclass(frozen=True, slots=True)
class UiEventBatch:
    events: tuple[UiEvent, ...]
    dropped: int = 0
