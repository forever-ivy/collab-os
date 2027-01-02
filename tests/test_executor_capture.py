"""observe 截图快速 PNG 编码、根窗口几何缓存、锁外编码与 --ruler 坐标标尺单元测试。"""

from __future__ import annotations

import io
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from collab_os.executor import (
    FakeExecutor,
    GuardedX11Executor,
    _draw_coordinate_ruler,
    _encode_png_fast,
)


def _bgrx_bytes(width: int, height: int, rgb: tuple[int, int, int] = (240, 245, 250)) -> bytes:
    r, g, b = rgb
    return bytes((b, g, r, 0)) * (width * height)


def _make_fake_x11_display(width: int, height: int) -> tuple[Mock, Mock, list[SimpleNamespace]]:
    events: list[SimpleNamespace] = []
    root = Mock()
    root.id = 1
    root.get_geometry.return_value = SimpleNamespace(width=width, height=height)
    root.get_image.side_effect = lambda x, y, w, h, fmt, mask: SimpleNamespace(data=_bgrx_bytes(w, h))

    dpy = Mock()
    dpy.screen.return_value = SimpleNamespace(root=root)
    dpy.pending_events.side_effect = lambda: len(events)
    dpy.next_event.side_effect = lambda: events.pop(0)
    return dpy, root, events


def test_draw_coordinate_ruler_preserves_size_and_does_not_mutate_by_default() -> None:
    base = Image.new("RGB", (1024, 680), color=(255, 255, 255))
    ruled = _draw_coordinate_ruler(base)

    assert ruled is not base
    assert ruled.size == (1024, 680)
    # 原图未被修改
    assert base.getpixel((100, 0)) == (255, 255, 255)
    assert base.getpixel((100, 100)) == (255, 255, 255)

    # 标尺副本在 100px 刻度与网格线处可见叠加，非网格区像素完全不变
    assert ruled.getpixel((100, 0)) != (255, 255, 255)
    assert ruled.getpixel((0, 100)) != (255, 255, 255)
    assert ruled.getpixel((100, 100)) != (255, 255, 255)
    assert ruled.getpixel((50, 0)) != (255, 255, 255)
    assert ruled.getpixel((137, 243)) == (255, 255, 255)


def test_draw_coordinate_ruler_handles_small_images_and_in_place() -> None:
    tiny = Image.new("RGB", (32, 24), color=(10, 20, 30))
    out = _draw_coordinate_ruler(tiny, in_place=True)
    assert out is tiny
    assert out.size == (32, 24)
    assert out.getpixel((15, 12)) == (10, 20, 30)


def test_encode_png_fast_uses_compress_level_1(monkeypatch: pytest.MonkeyPatch) -> None:
    img = Image.new("RGB", (160, 120), color=(220, 230, 240))
    captured_kwargs: dict[str, object] = {}
    orig_save = Image.Image.save

    def spy_save(self: Image.Image, fp: object, format: str | None = None, **params: object) -> None:
        captured_kwargs["format"] = format
        captured_kwargs.update(params)
        orig_save(self, fp, format=format, **params)

    monkeypatch.setattr(Image.Image, "save", spy_save)
    raw = _encode_png_fast(img)
    assert captured_kwargs["format"] == "PNG"
    assert captured_kwargs["compress_level"] == 1
    assert captured_kwargs["optimize"] is False

    decoded = Image.open(io.BytesIO(raw))
    assert decoded.size == (160, 120)
    assert decoded.getpixel((5, 5)) == (220, 230, 240)


def test_guarded_capture_caches_geometry_and_encodes_outside_io_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from collab_os import executor as exec_mod

    xauth = tmp_path / "Xauthority"
    xauth.write_bytes(b"cookie")
    ex = GuardedX11Executor(":99", str(xauth), draw_ruler=True)
    dpy, root, _ = _make_fake_x11_display(320, 240)
    ex._dpy = dpy

    lock_states: list[bool] = []
    orig_encode = exec_mod._encode_png_fast

    def spy_encode(img: Image.Image) -> bytes:
        lock_states.append(ex._io_lock.locked())
        return orig_encode(img)

    monkeypatch.setattr(exec_mod, "_encode_png_fast", spy_encode)

    for _ in range(3):
        png, w, h = ex.capture()
        assert (w, h) == (320, 240)
        decoded = Image.open(io.BytesIO(png))
        assert decoded.size == (320, 240)
        # 启用了 draw_ruler，(100, 0) 刻度点非纯底色，(145, 145) 仍为纯底色
        assert decoded.getpixel((100, 0)) != (240, 245, 250)
        assert decoded.getpixel((145, 145)) == (240, 245, 250)

    # 3 次截屏仅查 1 次根窗口几何信息
    assert root.get_geometry.call_count == 1
    # 所有 PNG 编码均在 _io_lock 之外完成
    assert lock_states == [False, False, False]

    # 连接断开后几何缓存必须清零
    ex._drop_display()
    assert ex._cached_geometry is None


def test_guarded_capture_refreshes_geometry_on_shrink_badmatch(tmp_path) -> None:
    from Xlib.error import BadMatch

    xauth = tmp_path / "Xauthority"
    xauth.write_bytes(b"cookie")
    ex = GuardedX11Executor(":99", str(xauth))
    dpy, root, _ = _make_fake_x11_display(400, 300)
    ex._dpy = dpy

    png1, w1, h1 = ex.capture()
    assert (w1, h1) == (400, 300)
    assert Image.open(io.BytesIO(png1)).size == (400, 300)

    # 模拟 Xephyr 缩放到 260x180：旧缓存尺寸的 get_image 触发 BadMatch
    root.get_geometry.return_value = SimpleNamespace(width=260, height=180)

    class _FakeBadMatch(BadMatch):
        def __init__(self) -> None:
            Exception.__init__(self, "BadMatch")

    def get_image_after_shrink(x: int, y: int, w: int, h: int, fmt: int, mask: int) -> SimpleNamespace:
        if w > 260 or h > 180:
            raise _FakeBadMatch()
        return SimpleNamespace(data=_bgrx_bytes(w, h))

    root.get_image.side_effect = get_image_after_shrink
    png2, w2, h2 = ex.capture()
    assert (w2, h2) == (260, 180)
    assert Image.open(io.BytesIO(png2)).size == (260, 180)
    assert root.get_geometry.call_count == 2


def test_guarded_capture_reframes_when_configure_notify_reports_growth(tmp_path) -> None:
    from Xlib import X

    xauth = tmp_path / "Xauthority"
    xauth.write_bytes(b"cookie")
    ex = GuardedX11Executor(":99", str(xauth))
    dpy, root, events = _make_fake_x11_display(300, 200)
    ex._dpy = dpy

    _, w1, h1 = ex.capture()
    assert (w1, h1) == (300, 200)

    # 模拟窗口放大到 480x360：get_image 往返期间收到 ConfigureNotify
    pushed = False

    def get_image_with_late_event(x: int, y: int, w: int, h: int, fmt: int, mask: int) -> SimpleNamespace:
        nonlocal pushed
        if not pushed:
            pushed = True
            events.append(SimpleNamespace(type=X.ConfigureNotify, window=root, width=480, height=360))
        return SimpleNamespace(data=_bgrx_bytes(w, h))

    root.get_image.side_effect = get_image_with_late_event
    png2, w2, h2 = ex.capture()
    assert (w2, h2) == (480, 360)
    assert Image.open(io.BytesIO(png2)).size == (480, 360)


def test_fake_executor_optional_ruler() -> None:
    plain_png, w1, h1 = FakeExecutor(240, 180).capture()
    ruled_png, w2, h2 = FakeExecutor(240, 180, draw_ruler=True).capture()
    assert (w1, h1) == (240, 180) == (w2, h2)
    plain_img = Image.open(io.BytesIO(plain_png))
    ruled_img = Image.open(io.BytesIO(ruled_png))
    assert plain_img.getpixel((100, 0)) == (245, 248, 250)
    assert ruled_img.getpixel((100, 0)) != (245, 248, 250)
