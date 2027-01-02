"""Shared colour, type and motion tokens for the control window."""

from dataclasses import dataclass

from collab_os.models import ControlState as State

CANVAS = "#101218"
TEXT = "#F3F5FA"
MUTED = "#A4ADBE"
BLUE = "#339CFF"
RED = "#FCA5A5"
DRAWER_WIDTH = 348
SHADOW = 14
GUTTER = 9
HUD_HEIGHT = 48
FRAME_MS = 17
MOVE_MS = 180
RIPPLE_MS = 540
TOAST_MS = 2200


@dataclass(frozen=True, slots=True)
class Appearance:
    colour: str
    label: str
    short: str
    period_ms: int = 0


STATES = {
    State.STOPPED: Appearance("#71717A", "工作区已停止", "停止"),
    State.IDLE: Appearance("#38BDF8", "工作区就绪", "就绪", 4200),
    State.AGENT_RUNNING: Appearance(BLUE, "智能体正在操作", "智能体", 3000),
    State.HANDOFF_PENDING: Appearance("#F59E0B", "正在交接…", "交接中", 1600),
    State.HUMAN_CONTROL: Appearance("#22C55E", "你已接管控制权", "人工"),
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
QWidget {{ color: {TEXT}; font: 13px "Inter", "Noto Sans CJK SC", "PingFang SC", sans-serif; }}
QLabel {{ background: transparent; border: none; }}
#card {{
    background: rgba(255,255,255,0.035); border-radius: 14px;
    border: 1px solid rgba(255,255,255,0.08);
}}
#headline {{ font-weight: 600; font-size: 26px; letter-spacing: -0.6px; }}
#heading {{ font-weight: 600; font-size: 13px; }}
#muted {{ color: {MUTED}; font-size: 12px; }}
#keycap {{
    color: #D2D6DF; font-size: 11px; padding: 0 6px;
    border: 1px solid rgba(255,255,255,0.14); border-radius: 6px;
    background: rgba(255,255,255,0.08);
}}
#segment {{
    background: rgba(0,0,0,0.25); border: 1px solid rgba(255,255,255,0.10); border-radius: 12px;
}}
QPushButton {{
    background: transparent; border: 1px solid transparent; border-radius: 14px;
    padding: 0 10px; font-weight: 500;
}}
QPushButton:hover {{ background: rgba(255,255,255,0.08); }}
QPushButton:pressed, QPushButton:checked {{ background: rgba(255,255,255,0.14); }}
QPushButton:focus {{ border-color: {BLUE}; }}
QPushButton#segmentOption {{ color: {MUTED}; padding: 0 10px; border-radius: 9px; font-size: 12px; }}
QPushButton#segmentOption:checked {{
    color: {TEXT}; border-color: rgba(255,255,255,0.10);
    background: qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 #3A414D,stop:1 #272D38);
}}
QPushButton#primary {{ background: #F8FAFC; color: #0B0D12; font-weight: 600; }}
QPushButton#primary:hover {{ background: #FFFFFF; }}
QPushButton#primary:pressed {{ background: #DDE3ED; }}
QPushButton#stop {{
    color: {RED}; border-color: rgba(248,113,113,0.34); background: rgba(239,68,68,0.14);
}}
QPushButton#stop:hover {{ background: rgba(239,68,68,0.24); }}
QPushButton#icon {{ padding: 0; }}
QPushButton#icon:checked {{ border-color: rgba(255,255,255,0.13); }}
QPushButton#icon:focus, QPushButton#icon:checked:focus {{ border-color: {BLUE}; }}
QPushButton#icon::menu-indicator {{ image: none; width: 0px; }}
QPushButton:disabled, QPushButton#primary:disabled {{
    color: #8994A5; background: rgba(255,255,255,0.06); border: none;
}}
#notice, #launchError {{
    border: 1px solid rgba(248,113,113,0.34); color: #FFC2C2;
    font-size: 12px; padding: 2px 8px; border-radius: 12px;
    background: qlineargradient(x1:0,y1:0,x2:0,y2:1,
        stop:0 rgba(110,47,57,0.62),stop:1 rgba(92,32,45,0.46));
}}
#launchError {{ background: rgba(239,68,68,0.12); padding: 5px 12px; }}
QScrollArea, QListWidget, QTextEdit {{
    border: none; background: transparent; selection-background-color: #24548A;
}}
QScrollArea:focus {{ border: 1px solid {BLUE}; }}
QMenu {{
    background: #1B1F29; color: {TEXT}; border: 1px solid rgba(255,255,255,0.14);
    border-radius: 10px; padding: 4px;
}}
QMenu::item {{ padding: 6px 14px; border-radius: 6px; }}
QMenu::item:selected {{ background: rgba(51,156,255,0.26); }}
QMenu::item:disabled {{ color: #6E7787; }}
QMenu::separator {{ height: 1px; background: rgba(255,255,255,0.10); margin: 4px 8px; }}
QScrollBar {{ background: transparent; border: none; }}
QScrollBar:vertical {{ width: 9px; }}
QScrollBar:horizontal {{ height: 9px; }}
QScrollBar::handle {{ border-radius: 4px; background: #3D4553; min-height: 20px; min-width: 20px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QToolTip {{ color: {TEXT}; background: #232833; padding: 4px; border: 1px solid #414857; }}
QMessageBox {{ background: {CANVAS}; }}
QMessageBox QPushButton {{
    background: #F8FAFC; color: #0B0D12; border-radius: 14px; min-height: 28px;
}}
"""
