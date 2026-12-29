"""Shared colour, type and motion tokens for the control window."""

from dataclasses import dataclass

from collab_os.models import ControlState as State

CANVAS = "#0E1014"
SURFACE = "#161920"
LINE = "#2A2E37"
TEXT = "#F3F5FA"
MUTED = "#9BA4B6"
BLUE = "#339CFF"
RED = "#FF717D"
DRAWER_WIDTH = 348
GUTTER = 10
FRAME_MS = 17
MOVE_MS = 180
RIPPLE_MS = 420
TOAST_MS = 1800


@dataclass(frozen=True, slots=True)
class Appearance:
    colour: str
    label: str
    short: str
    period_ms: int = 0


STATES = {
    State.STOPPED: Appearance("#71717A", "工作区已停止", "停止"),
    State.IDLE: Appearance("#38BDF8", "工作区就绪 · 等待智能体观察", "就绪", 3600),
    State.AGENT_RUNNING: Appearance(BLUE, "智能体正在操作工作区 · 按 Esc 急停", "智能体", 2400),
    State.HANDOFF_PENDING: Appearance("#F59E0B", "正在交接，等待在途动作收尾…", "交接中", 1200),
    State.HUMAN_CONTROL: Appearance("#22C55E", "你已接管控制权 · 可直接操作", "人工"),
}
TAKEOVER_STATES = (State.IDLE, State.AGENT_RUNNING)
GUARD_MESSAGES = {
    "STALE_GENERATION": "已拦截旧代次动作，人工修改受到保护",
    "STALE_VIEW": "已拦截过期或重复使用的画面",
    "HUMAN_IN_CONTROL": "人工控制中，已拦截智能体请求",
}


def guard_message(code: str) -> str:
    return GUARD_MESSAGES.get(code, f"已拦截智能体请求 · {code}")


STYLE = f"""
QMainWindow, #shell {{ background: {CANVAS}; }}
#shell {{ border-radius: 18px; }}
QWidget {{ color: {TEXT}; font: 13px "Noto Sans CJK SC", "PingFang SC", sans-serif; }}
QLabel {{ background: transparent; border: none; }}
#hud, #card, #welcome {{ background: {SURFACE}; border: 1px solid {LINE}; }}
#hud {{ border-radius: 28px; }}
#card {{ border-radius: 14px; }}
#welcome {{ border-radius: 22px; }}
#headline {{ font-weight: 600; font-size: 21px; }}
#heading {{ font-weight: 600; font-size: 14px; }}
#muted {{ color: {MUTED}; font-size: 12px; }}
#segment {{ border-radius: 17px; background: {CANVAS}; border: 1px solid {LINE}; }}
QPushButton {{
    background: transparent; border: 1px solid transparent; border-radius: 16px;
    padding: 0 13px; font-weight: 500;
}}
QPushButton:hover {{ background: #292E39; }}
QPushButton:pressed {{ background: #373E4C; }}
QPushButton:checked {{ background: #293242; color: #B8DBFF; }}
QPushButton:focus {{ border-color: {BLUE}; }}
QPushButton#segmentOption {{ color: {MUTED}; padding: 0 10px; border-radius: 14px; }}
QPushButton#segmentOption:checked {{ color: {TEXT}; background: #2A313F; }}
QPushButton#primary {{ background: {BLUE}; color: #071424; font-weight: 600; }}
QPushButton#primary:hover {{ background: #66B6FF; }}
QPushButton#primary:pressed {{ background: #248BEA; }}
QPushButton#stop {{ background: #361F27; color: #FF929B; border-color: #532830; }}
QPushButton#stop:hover {{ background: #51252F; }}
QPushButton#icon {{ padding: 0; }}
QPushButton:disabled, QPushButton#primary:disabled {{
    color: #8994A5; background: #202632; border: none;
}}
#toast {{
    background: #311E25; border: 1px solid #63313E; border-radius: 10px;
    color: #FFADB5; padding: 6px 12px;
}}
QScrollArea, QListWidget, QTextEdit {{
    border: none; background: transparent; selection-background-color: #24548A;
}}
QScrollBar {{ background: transparent; border: none; }}
QScrollBar:vertical {{ width: 9px; }}
QScrollBar:horizontal {{ height: 9px; }}
QScrollBar::handle {{ border-radius: 4px; background: #3D4553; min-height: 20px; min-width: 20px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QToolTip {{ color: {TEXT}; background: #232833; padding: 4px; border: 1px solid #414857; }}
"""
