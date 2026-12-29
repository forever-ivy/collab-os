"""受控 X11 短动作执行器（GuardedX11Executor）与离线单测假执行器（FakeExecutor）。"""

from __future__ import annotations

import io
import os
import shutil
import signal
import subprocess
import threading
import time
from typing import Protocol

from PIL import Image

from .models import normalize_key
from .workspace import _system_process_env


class DisplayUnavailableError(RuntimeError):
    """工作区显示连接不可达或已关闭（Fail-Closed，绝不回退主桌面）。"""


class DesktopExecutor(Protocol):
    """仲裁器与底层桌面之间的统一最小接口，便于两人并行开发与离线单测。"""

    def capture(self) -> tuple[bytes, int, int]: ...

    def run_click(self, x: int, y: int) -> None: ...

    def run_type_text(self, text: str) -> None: ...

    def run_press(self, key: str) -> None: ...

    def release_all_keys(self) -> None: ...

    def close(self) -> None: ...


# 模块级锁：仅在 python-xlib 握手读取 XAUTHORITY 的微秒级窗口内保护环境变量，绝不外泄给主桌面。
_XAUTH_ENV_LOCK = threading.Lock()

# 需要强制释放的修饰键 KeySym 列表
_MODIFIER_KEYSYMS = (
    "Shift_L",
    "Shift_R",
    "Control_L",
    "Control_R",
    "Alt_L",
    "Alt_R",
    "Super_L",
    "Super_R",
)


class GuardedX11Executor:
    """严格绑定到指定虚拟工作区 DISPLAY（如 :99）的 X11 执行器。

    安全红线：
    1. 绝不读取宿主默认 DISPLAY 作为回退。
    2. 所有 X11 截屏与 XTEST 注入均指向独立工作区显示连接。
    3. 中文短文本通过受控短生命周期 xclip 进程组粘贴后立即 killpg + wait 回收，不留孤儿进程。
    """

    def __init__(self, display_str: str, xauth_path: str) -> None:
        if not display_str or not display_str.startswith(":"):
            raise ValueError(f"无效的工作区显示号: {display_str!r}")
        if not xauth_path:
            raise ValueError("必须提供工作区独立 XAUTHORITY 文件路径")
        self._display_str = display_str
        self._xauth_path = xauth_path
        self._io_lock = threading.Lock()
        self._closed = False
        self._dpy = None

    def _ws_env(self) -> dict[str, str]:
        env = {
            "DISPLAY": self._display_str,
            "XAUTHORITY": self._xauth_path,
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        return _system_process_env(env)

    def _ensure_display(self):
        if self._closed or not os.path.exists(self._xauth_path):
            raise DisplayUnavailableError(f"工作区显示 {self._display_str} 已关闭或认证文件不存在")
        if self._dpy is not None:
            return self._dpy

        from Xlib import display as xdisplay  # 延迟导入，便于非 X11 离线环境跑单测

        with _XAUTH_ENV_LOCK:
            old_xauth = os.environ.get("XAUTHORITY")
            old_disp = os.environ.get("DISPLAY")
            try:
                os.environ["XAUTHORITY"] = self._xauth_path
                os.environ["DISPLAY"] = self._display_str
                self._dpy = xdisplay.Display(self._display_str)
            except Exception as exc:
                self._dpy = None
                raise DisplayUnavailableError(f"无法连接工作区显示 {self._display_str}: {exc}") from exc
            finally:
                if old_xauth is None:
                    os.environ.pop("XAUTHORITY", None)
                else:
                    os.environ["XAUTHORITY"] = old_xauth
                if old_disp is None:
                    os.environ.pop("DISPLAY", None)
                else:
                    os.environ["DISPLAY"] = old_disp
        return self._dpy

    def _drop_display(self) -> None:
        if self._dpy is not None:
            try:
                self._dpy.close()
            except Exception:
                pass
            self._dpy = None

    def capture(self) -> tuple[bytes, int, int]:
        """直接从工作区 X11 根窗口读取 ZPixmap 并编码为 PNG。"""
        from Xlib import X

        with self._io_lock:
            try:
                dpy = self._ensure_display()
                root = dpy.screen().root
                geom = root.get_geometry()
                width, height = int(geom.width), int(geom.height)
                raw = root.get_image(0, 0, width, height, X.ZPixmap, 0xFFFFFFFF)
                # 24/32-bit Xephyr 小端序 ZPixmap 像素布局为 BGRX
                img = Image.frombytes("RGB", (width, height), raw.data, "raw", "BGRX")
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                return buf.getvalue(), width, height
            except DisplayUnavailableError:
                raise
            except Exception as exc:
                self._drop_display()
                raise DisplayUnavailableError(f"工作区 {self._display_str} 截屏失败: {exc}") from exc

    def run_click(self, x: int, y: int) -> None:
        """通过 XTEST 向工作区发送左键单击。"""
        from Xlib import X
        from Xlib.ext import xtest

        with self._io_lock:
            try:
                dpy = self._ensure_display()
                xtest.fake_input(dpy, X.MotionNotify, x=int(x), y=int(y))
                dpy.sync()
                time.sleep(0.02)
                xtest.fake_input(dpy, X.ButtonPress, detail=1)
                dpy.sync()
                time.sleep(0.02)
                xtest.fake_input(dpy, X.ButtonRelease, detail=1)
                dpy.sync()
            except DisplayUnavailableError:
                raise
            except Exception as exc:
                self._drop_display()
                raise DisplayUnavailableError(f"工作区 {self._display_str} 点击失败: {exc}") from exc

    def run_type_text(self, text: str) -> None:
        """向工作区当前焦点控件输入短文本（ASCII 与中文双通路，零剪贴板进程残留）。"""
        with self._io_lock:
            # 先确认工作区显示仍然存活，绝不回退主桌面
            self._ensure_display()
            xdotool = shutil.which("xdotool")
            if not xdotool:
                raise DisplayUnavailableError("缺少 xdotool 工具")

            env = self._ws_env()
            if text.isascii():
                res = subprocess.run(
                    [xdotool, "type", "--clearmodifiers", "--delay", "12", "--", text],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=False,
                )
                if res.returncode != 0:
                    raise DisplayUnavailableError(f"xdotool 输入失败: {res.stderr.strip()}")
                return

            # 含中文/非 ASCII 文本：使用受控 xclip 进程组写入 :99 剪贴板，Ctrl+V 后立刻彻底回收
            xclip = shutil.which("xclip")
            if not xclip:
                raise DisplayUnavailableError("输入中文需要 xclip 工具")

            clip_proc = subprocess.Popen(
                [xclip, "-selection", "clipboard", "-i"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
            try:
                assert clip_proc.stdin is not None
                clip_proc.stdin.write(text.encode("utf-8"))
                clip_proc.stdin.close()
                time.sleep(0.08)

                res = subprocess.run(
                    [xdotool, "key", "--clearmodifiers", "ctrl+v"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=False,
                )
                if res.returncode != 0:
                    raise DisplayUnavailableError(f"中文粘贴失败: {res.stderr.strip()}")
                # 等待目标 GTK/浏览器窗口完成 UTF8_STRING 读取
                time.sleep(0.18)
            finally:
                try:
                    os.killpg(clip_proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    clip_proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(clip_proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    try:
                        clip_proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        pass

    def run_press(self, key: str) -> None:
        """发送白名单单键按压与释放。"""
        mapped = normalize_key(key)
        if mapped is None:
            raise ValueError(f"非白名单按键: {key!r}")
        keysym_name, _ = mapped

        from Xlib import XK, X
        from Xlib.ext import xtest

        with self._io_lock:
            try:
                dpy = self._ensure_display()
                keysym = XK.string_to_keysym(keysym_name)
                keycode = dpy.keysym_to_keycode(keysym)
                if not keycode:
                    raise DisplayUnavailableError(f"无法在 {self._display_str} 解析按键 {keysym_name}")
                xtest.fake_input(dpy, X.KeyPress, detail=keycode)
                dpy.sync()
                time.sleep(0.02)
                xtest.fake_input(dpy, X.KeyRelease, detail=keycode)
                dpy.sync()
            except DisplayUnavailableError:
                raise
            except Exception as exc:
                self._drop_display()
                raise DisplayUnavailableError(f"工作区 {self._display_str} 按键失败: {exc}") from exc

    def release_all_keys(self) -> None:
        """在锁外兜底释放所有常见修饰键与鼠标键，避免中断造成粘滞按键。"""
        with self._io_lock:
            if self._closed:
                return
            try:
                from Xlib import XK, X
                from Xlib.ext import xtest

                dpy = self._ensure_display()
                for sym_name in _MODIFIER_KEYSYMS:
                    keysym = XK.string_to_keysym(sym_name)
                    keycode = dpy.keysym_to_keycode(keysym)
                    if keycode:
                        xtest.fake_input(dpy, X.KeyRelease, detail=keycode)
                for btn in (1, 2, 3):
                    xtest.fake_input(dpy, X.ButtonRelease, detail=btn)
                dpy.sync()
            except Exception:
                # 工作区可能已退出，释键失败不抛出次生异常
                self._drop_display()

    def close(self) -> None:
        with self._io_lock:
            self._closed = True
            self._drop_display()


class FakeExecutor:
    """离线并发测试用假执行器：支持人为注入延迟、阻塞栅栏与故障。"""

    def __init__(self, width: int = 800, height: int = 600) -> None:
        self.width = width
        self.height = height
        self.document_text: str = ""
        self.ops: list[tuple[str, object]] = []
        self.release_calls: int = 0
        self.closed: bool = False
        self.fail_display: bool = False

        # 测试钩子：允许单测精确卡在动作/截图中间以构造真实并发竞态
        self.on_capture_enter: threading.Event | None = None
        self.capture_gate: threading.Event | None = None
        self.on_action_enter: threading.Event | None = None
        self.action_gate: threading.Event | None = None
        self.action_delay_sec: float = 0.0

    def _make_png(self) -> bytes:
        img = Image.new("RGB", (self.width, self.height), color=(245, 248, 250))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    def _check_alive(self) -> None:
        if self.closed or self.fail_display:
            raise DisplayUnavailableError("FakeExecutor 工作区不可达")

    def capture(self) -> tuple[bytes, int, int]:
        self._check_alive()
        if self.on_capture_enter is not None:
            self.on_capture_enter.set()
        if self.capture_gate is not None:
            self.capture_gate.wait(timeout=5.0)
        self._check_alive()
        return self._make_png(), self.width, self.height

    def _wait_action_hook(self) -> None:
        if self.on_action_enter is not None:
            self.on_action_enter.set()
        if self.action_gate is not None:
            self.action_gate.wait(timeout=5.0)
        if self.action_delay_sec > 0:
            time.sleep(self.action_delay_sec)

    def run_click(self, x: int, y: int) -> None:
        self._check_alive()
        self._wait_action_hook()
        self._check_alive()
        self.ops.append(("click", (x, y)))

    def run_type_text(self, text: str) -> None:
        self._check_alive()
        self._wait_action_hook()
        self._check_alive()
        self.document_text += text
        self.ops.append(("type_text", text))

    def run_press(self, key: str) -> None:
        self._check_alive()
        self._wait_action_hook()
        self._check_alive()
        if key.lower() in ("enter", "return"):
            self.document_text += "\n"
        self.ops.append(("press", key))

    def release_all_keys(self) -> None:
        self.release_calls += 1

    def close(self) -> None:
        self.closed = True
