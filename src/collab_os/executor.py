"""受控 X11 短动作执行器（GuardedX11Executor）与离线单测假执行器（FakeExecutor）。"""

from __future__ import annotations

import inspect
import io
import os
import shutil
import signal
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any, Protocol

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
_IO_TIMEOUT_SEC = 0.35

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


def _pressed_keys(keymap: list[int]) -> set[int]:
    """XQueryKeymap 按低位到高位排列，0–7 是 X11 保留键码。"""
    if len(keymap) != 32:
        raise DisplayUnavailableError("X11 返回的按键位图长度异常")
    return {code for code in range(8, 256) if keymap[code // 8] & (1 << (code % 8))}


def _bounded_call(call: Callable[[], Any], timeout: float) -> Any:
    """限制调用者等待的总时长，超时后允许急停线程独立回收进程组。"""
    deadline = time.monotonic() + timeout
    if timeout <= 0:
        raise TimeoutError("工作区操作已超时")
    result = Future()

    def run() -> None:
        try:
            result.set_result(call())
        except Exception as exc:  # noqa: BLE001 - 原样传回调用线程
            result.set_exception(exc)

    threading.Thread(target=run, name="workspace-io", daemon=True).start()
    return result.result(timeout=max(0.0, deadline - time.monotonic()))


class GuardedX11Executor:
    """严格绑定到指定虚拟工作区 DISPLAY（如 :99）的 X11 执行器。

    安全红线：
    1. 绝不读取宿主默认 DISPLAY 作为回退。
    2. 所有 X11 截屏与 XTEST 注入均指向独立工作区显示连接。
    3. 中文短文本通过受控短生命周期 xclip 进程组粘贴后立即 killpg + wait 回收，不留孤儿进程。
    """

    def __init__(self, display_str: str, xauth_path: str, *, png_compress_level: int = 1) -> None:
        if not display_str or not display_str.startswith(":"):
            raise ValueError(f"无效的工作区显示号: {display_str!r}")
        if not xauth_path:
            raise ValueError("必须提供工作区独立 XAUTHORITY 文件路径")
        if isinstance(png_compress_level, bool) or not isinstance(png_compress_level, int) or not (0 <= png_compress_level <= 9):
            raise ValueError(f"png_compress_level 必须为 0 到 9 之间的整数: {png_compress_level!r}")
        self._display_str = display_str
        self._xauth_path = xauth_path
        self._png_compress_level = png_compress_level
        self._io_lock = threading.Lock()
        self._closed = False
        self._dpy = None
        self._cached_geometry: tuple[int, int] | None = None
        self._geometry_events_dpy: Any = None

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
        self._cached_geometry = None
        self._geometry_events_dpy = None
        if self._dpy is not None:
            from Xlib.error import ConnectionClosedError, DisplayError, XError

            try:
                self._dpy.close()
            except (OSError, ConnectionClosedError, DisplayError, XError):
                pass  # X11 已断开
            finally:
                self._dpy = None

    def _subscribe_geometry_events(self, dpy: Any, root: Any) -> None:
        """首次连接时在根窗口订阅 StructureNotifyMask，用于感知 Xephyr 尺寸变化。"""
        if self._geometry_events_dpy is dpy:
            return
        from Xlib import X

        change_attributes = getattr(root, "change_attributes", None)
        if callable(change_attributes):
            try:
                change_attributes(event_mask=X.StructureNotifyMask)
            except (AttributeError, TypeError):
                pass  # 兼容精简测试替身
        self._geometry_events_dpy = dpy

    def _drain_configure_events(self, dpy: Any) -> None:
        """非阻塞排空挂起的 X11 事件，收到 ConfigureNotify 时立即失效几何缓存。"""
        from Xlib import X

        pending_fn = getattr(dpy, "pending_events", None)
        next_fn = getattr(dpy, "next_event", None)
        if not callable(pending_fn) or not callable(next_fn):
            return
        count = pending_fn()
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            return
        for _ in range(count):
            event = next_fn()
            if getattr(event, "type", None) == X.ConfigureNotify:
                self._cached_geometry = None

    def capture(self) -> tuple[bytes, int, int]:
        """直接从工作区 X11 根窗口读取 ZPixmap 并编码为 PNG。"""
        from Xlib import X

        with self._io_lock:
            try:
                dpy = self._ensure_display()
                root = dpy.screen().root
                self._subscribe_geometry_events(dpy, root)
                self._drain_configure_events(dpy)

                used_cache = self._cached_geometry is not None
                if used_cache:
                    width, height = self._cached_geometry
                else:
                    geom = root.get_geometry()
                    width, height = int(geom.width), int(geom.height)
                    self._cached_geometry = (width, height)

                try:
                    raw = root.get_image(0, 0, width, height, X.ZPixmap, 0xFFFFFFFF)
                except DisplayUnavailableError:
                    raise
                except Exception:
                    if not used_cache:
                        raise
                    # 窗口可能已缩小导致 BadMatch：清空缓存并重新查询几何后重试一次
                    self._cached_geometry = None
                    geom = root.get_geometry()
                    width, height = int(geom.width), int(geom.height)
                    self._cached_geometry = (width, height)
                    raw = root.get_image(0, 0, width, height, X.ZPixmap, 0xFFFFFFFF)

                raw_data = bytes(raw.data)
            except DisplayUnavailableError:
                raise
            except Exception as exc:
                self._drop_display()
                raise DisplayUnavailableError(f"工作区 {self._display_str} 截屏失败: {exc}") from exc

        # 24/32-bit Xephyr 小端序 ZPixmap 像素布局为 BGRX；在锁外解码与 PNG 压缩，避免阻塞急停/释键
        img = Image.frombytes("RGB", (width, height), raw_data, "raw", "BGRX")
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=self._png_compress_level)
        return buf.getvalue(), width, height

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

    def _locked_io(self, operation: Callable[[], None], timeout_sec: float | None) -> None:
        timeout = _IO_TIMEOUT_SEC if timeout_sec is None else max(0.0, timeout_sec)
        deadline = time.monotonic() + timeout

        def run() -> None:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._io_lock.acquire(timeout=remaining):
                raise TimeoutError("等待工作区显示锁超时")
            try:
                operation()
            finally:
                self._io_lock.release()

        # 锁和 Xlib 请求共用一个截止时间。超时时由原线程持锁直到 I/O 真正退出。
        _bounded_call(run, timeout)

    def release_all_keys(self, *, timeout_sec: float | None = None) -> None:
        """同步释放所有按下的键及鼠标按钮。交接方必须能区分成功和显示故障。"""
        self._locked_io(self._release_keys_locked, timeout_sec)

    def _release_keys_locked(self) -> None:
        try:
            from Xlib import XK, X
            from Xlib.ext import xtest

            dpy = self._ensure_display()
            keys = _pressed_keys(dpy.query_keymap())
            for name in _MODIFIER_KEYSYMS:
                code = dpy.keysym_to_keycode(XK.string_to_keysym(name))
                if code and 8 <= code <= 255:
                    keys.add(code)
            for code in sorted(keys):
                xtest.fake_input(dpy, X.KeyRelease, detail=code)
            for btn in (1, 2, 3):
                xtest.fake_input(dpy, X.ButtonRelease, detail=btn)
            dpy.sync()
            remaining = _pressed_keys(dpy.query_keymap())
            if remaining:
                raise DisplayUnavailableError(f"工作区按键仍未释放: {sorted(remaining)}")
        except (DisplayUnavailableError, TimeoutError):
            raise
        except Exception as exc:
            self._drop_display()
            raise DisplayUnavailableError(f"工作区 {self._display_str} 释键失败: {exc}") from exc

    def close(self, *, timeout_sec: float | None = None) -> None:
        # python-xlib 会在 select() 中等回复。必须先唤醒持锁的 get_image，再尝试获取锁。
        self._closed = True
        sock = getattr(getattr(self._dpy, "display", None), "socket", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # 另一线程已断开
        self._locked_io(self._drop_display, timeout_sec)


def _executor_io(method: Callable[..., None], timeout: float) -> None:
    """原生 X11 方法自行限时。兼容无参旧接口，并限制不遵守 timeout 的第三方实现。"""
    if getattr(method, "__func__", None) in (GuardedX11Executor.release_all_keys, GuardedX11Executor.close):
        method(timeout_sec=timeout)
        return

    def invoke() -> None:
        if "timeout_sec" in inspect.signature(method).parameters:
            method(timeout_sec=timeout)
        else:
            method()

    _bounded_call(invoke, timeout)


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
