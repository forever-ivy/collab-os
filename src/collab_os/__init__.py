"""Linux 虚拟桌面人机协同与控制权管理系统（首版精简实现）。"""

from .models import (
    ALLOWED_KEYS,
    ControlState,
    ErrorCode,
    EventRecord,
    Observation,
    ProcessRecord,
    ToolResponse,
    WorkspaceConfig,
)
from .workspace import WorkspaceManager

__all__ = [
    "ALLOWED_KEYS",
    "ControlState",
    "ErrorCode",
    "EventRecord",
    "Observation",
    "ProcessRecord",
    "ToolResponse",
    "WorkspaceConfig",
    "WorkspaceManager",
]
