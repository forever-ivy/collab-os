"""GuardedX11Executor.capture 的快速 PNG 压缩、几何缓存、锁外编码单测与基准测试。"""

from __future__ import annotations

import io
import random
import statistics
import threading
import time
from collections import deque
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image, ImageDraw
from Xlib import X
from Xlib.error import BadMatch

from collab_os.executor import DisplayUnavailableError, GuardedX11Executor


def _bad_match() -> BadMatch:
    return BadMatch(None, b"\x00" * 32)


def _make_rgb_image(width: int, height: int) -> Image.Image:
    """生成带渐变与色块的 RGB 测试图，便于验证无损 PNG 往返一致性。"""
    img = Image.new("RGB", (width, height))
    pixels = img.load()
    for y in range(height):
        for x in range(width):
            pixels[x, y] = ((x * 7 + y * 3) % 256, (x * 5 + y * 11) % 256, (x * 13 + y * 17) % 256)
    return img


def _make_synthetic_ui_image(width: int = 1024, height: int = 680) -> Image.Image:
    img = Image.new("RGB", (width, height), (242, 245, 249))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, width, 44), fill=(32, 38, 46))
    draw.rectangle((0, 44, 220, height), fill=(230, 234, 240))
    for i in range(10):
        y = 64 + i * 56
        draw.rounded_rectangle(
            (240, y, width - 24, y + 44),
            radius=6,
            fill=(255, 255, 255),
            outline=(205, 212, 220),
        )
        draw.rectangle((256, y + 14, 480, y + 28), fill=(60, 72, 88))
    return img


def _make_high_entropy_bgrx(width: int = 1024, height: int = 680, seed: int = 42) -> bytes:
    return random.Random(seed).randbytes(width * height * 4)


class _FakeRoot:
    def __init__(self, width: int, height: int, data: bytes | None = None) -> None:
        self.width = width
        self.height = height
        self.data = data if data is not None else _make_rgb_image(width, height).tobytes("raw", "BGRX")
        self.geometry_calls = 0
        self.image_calls: list[tuple[int, int]] = []
        self.event_masks: list[int] = []
        self.fail_next_get_image: Exception | None = None
        self.fail_all_get_image: Exception | None = None

    def change_attributes(self, *, event_mask: int) -> None:
        self.event_masks.append(event_mask)

    def get_geometry(self) -> SimpleNamespace:
        self.geometry_calls += 1
        return SimpleNamespace(width=self.width, height=self.height)

    def get_image(self, x: int, y: int, width: int, height: int, fmt: int, plane_mask: int) -> SimpleNamespace:
        assert (x, y, fmt, plane_mask) == (0, 0, X.ZPixmap, 0xFFFFFFFF)
        self.image_calls.append((width, height))
        if self.fail_all_get_image is not None:
            raise self.fail_all_get_image
        if self.fail_next_get_image is not None:
            exc = self.fail_next_get_image
            self.fail_next_get_image = None
            raise exc
        if width > self.width or height > self.height:
            raise _bad_match()
        return SimpleNamespace(data=self.data)

    def resize(self, width: int, height: int, data: bytes | None = None) -> None:
        self.width = width
        self.height = height
        self.data = data if data is not None else _make_rgb_image(width, height).tobytes("raw", "BGRX")


class _FakeDisplay:
    def __init__(self, root: _FakeRoot) -> None:
        self.root = root
        self.events: deque[SimpleNamespace] = deque()
        self.closed = False

    def screen(self) -> SimpleNamespace:
        return SimpleNamespace(root=self.root)

    def pending_events(self) -> int:
        return len(self.events)

    def next_event(self) -> SimpleNamespace:
        return self.events.popleft()

    def close(self) -> None:
        self.closed = True


def _make_executor(tmp_path, *, width: int = 64, height: int = 48, png_compress_level: int = 1):
    xauth = tmp_path / "Xauthority"
    xauth.write_bytes(b"cookie")
    executor = GuardedX11Executor(":99", str(xauth), png_compress_level=png_compress_level)
    root = _FakeRoot(width, height)
    dpy = _FakeDisplay(root)
    executor._dpy = dpy
    return executor, dpy, root


@pytest.mark.parametrize("level", [0, 1, 6, 9])
def test_capture_lossless_png_round_trip(tmp_path, level):
    src = _make_rgb_image(80, 60)
    xauth = tmp_path / "Xauthority"
    xauth.write_bytes(b"cookie")
    executor = GuardedX11Executor(":99", str(xauth), png_compress_level=level)
    root = _FakeRoot(80, 60, src.tobytes("raw", "BGRX"))
    executor._dpy = _FakeDisplay(root)

    png_bytes, width, height = executor.capture()

    assert (width, height) == (80, 60)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    decoded = Image.open(io.BytesIO(png_bytes))
    assert decoded.format == "PNG"
    assert decoded.mode == "RGB"
    assert decoded.size == (80, 60)
    assert decoded.tobytes() == src.tobytes()


@pytest.mark.parametrize("bad_level", [-1, 10, True, False, 1.5, "1", None])
def test_png_compress_level_validation(tmp_path, bad_level):
    xauth = tmp_path / "Xauthority"
    xauth.write_bytes(b"cookie")
    with pytest.raises(ValueError, match="png_compress_level"):
        GuardedX11Executor(":99", str(xauth), png_compress_level=bad_level)


def test_png_compress_level_is_keyword_only_and_defaults_to_1(tmp_path):
    xauth = tmp_path / "Xauthority"
    xauth.write_bytes(b"cookie")
    executor = GuardedX11Executor(":99", str(xauth))
    assert executor._png_compress_level == 1
    with pytest.raises(TypeError):
        GuardedX11Executor(":99", str(xauth), 1)  # type: ignore[misc]


def test_cached_geometry_reused_across_frames_and_subscribes_once(tmp_path):
    executor, _dpy, root = _make_executor(tmp_path, width=120, height=90)

    for _ in range(5):
        _png, width, height = executor.capture()
        assert (width, height) == (120, 90)

    assert root.geometry_calls == 1
    assert root.event_masks == [X.StructureNotifyMask]
    assert len(root.image_calls) == 5


def test_configure_notify_invalidates_cached_geometry(tmp_path):
    executor, dpy, root = _make_executor(tmp_path, width=100, height=80)

    _, w1, h1 = executor.capture()
    assert (w1, h1) == (100, 80)
    assert root.geometry_calls == 1

    # 非 ConfigureNotify 事件不应使缓存失效
    dpy.events.append(SimpleNamespace(type=X.MapNotify))
    _, w2, h2 = executor.capture()
    assert (w2, h2) == (100, 80)
    assert root.geometry_calls == 1

    # 窗口扩大并投递 ConfigureNotify 后，应重新查询几何
    root.resize(160, 120)
    dpy.events.append(SimpleNamespace(type=X.ConfigureNotify))
    _, w3, h3 = executor.capture()
    assert (w3, h3) == (160, 120)
    assert root.geometry_calls == 2
    assert executor._cached_geometry == (160, 120)


def test_drop_display_invalidates_cached_geometry_and_resubscribes(tmp_path):
    executor, dpy1, root1 = _make_executor(tmp_path, width=100, height=80)

    executor.capture()
    assert executor._cached_geometry == (100, 80)
    assert root1.event_masks == [X.StructureNotifyMask]

    executor._drop_display()
    assert dpy1.closed is True
    assert executor._dpy is None
    assert executor._cached_geometry is None

    root2 = _FakeRoot(200, 150)
    executor._dpy = _FakeDisplay(root2)
    _, w, h = executor.capture()
    assert (w, h) == (200, 150)
    assert root2.geometry_calls == 1
    assert root2.event_masks == [X.StructureNotifyMask]


def test_badmatch_on_shrink_retries_once_and_recovers(tmp_path):
    executor, _dpy, root = _make_executor(tmp_path, width=160, height=120)

    _, w1, h1 = executor.capture()
    assert (w1, h1) == (160, 120)
    assert root.geometry_calls == 1

    # 未收到 ConfigureNotify 但窗口已缩小：首次用旧缓存调用 get_image 触发 BadMatch，清空缓存重查后一次重试成功
    root.resize(96, 72)
    _, w2, h2 = executor.capture()
    assert (w2, h2) == (96, 72)
    assert root.geometry_calls == 2
    assert root.image_calls == [(160, 120), (160, 120), (96, 72)]
    assert executor._cached_geometry == (96, 72)


def test_retry_exhaustion_and_uncached_failure_drop_display(tmp_path):
    executor, dpy, root = _make_executor(tmp_path, width=64, height=48)
    executor.capture()
    assert root.geometry_calls == 1

    # 缓存命中但连续两次 get_image 失败：只重试一次，然后断开显示并清空缓存
    root.fail_all_get_image = _bad_match()
    with pytest.raises(DisplayUnavailableError, match="截屏失败"):
        executor.capture()
    assert root.geometry_calls == 2
    assert len(root.image_calls) == 3  # 1 初始 + 1 缓存尝试 + 1 重试
    assert dpy.closed is True
    assert executor._dpy is None
    assert executor._cached_geometry is None

    # 未命中缓存时首次 get_image 失败：不应重试，直接断开显示
    root2 = _FakeRoot(64, 48)
    root2.fail_all_get_image = _bad_match()
    dpy2 = _FakeDisplay(root2)
    executor._dpy = dpy2
    with pytest.raises(DisplayUnavailableError, match="截屏失败"):
        executor.capture()
    assert root2.geometry_calls == 1
    assert len(root2.image_calls) == 1
    assert dpy2.closed is True


def test_lightweight_mocks_without_event_methods_remain_compatible(tmp_path):
    xauth = tmp_path / "Xauthority"
    xauth.write_bytes(b"cookie")
    bgrx = _make_rgb_image(32, 24).tobytes("raw", "BGRX")

    # 1. 极简 SimpleNamespace 替身（不含 change_attributes / pending_events / next_event）
    minimal_root = SimpleNamespace(
        get_geometry=lambda: SimpleNamespace(width=32, height=24),
        get_image=lambda x, y, w, h, fmt, mask: SimpleNamespace(data=bgrx),
    )
    ex1 = GuardedX11Executor(":99", str(xauth))
    ex1._dpy = SimpleNamespace(screen=lambda: SimpleNamespace(root=minimal_root))
    png1, w1, h1 = ex1.capture()
    assert (w1, h1) == (32, 24) and png1.startswith(b"\x89PNG\r\n\x1a\n")

    # 2. 裸 Mock 替身（pending_events 返回 Mock 而非 int，不应报错或死循环）
    mock_dpy = Mock()
    mock_root = mock_dpy.screen.return_value.root
    mock_root.get_geometry.return_value = SimpleNamespace(width=32, height=24)
    mock_root.get_image.return_value = SimpleNamespace(data=bgrx)
    ex2 = GuardedX11Executor(":99", str(xauth))
    ex2._dpy = mock_dpy
    png2, w2, h2 = ex2.capture()
    assert (w2, h2) == (32, 24) and png2.startswith(b"\x89PNG\r\n\x1a\n")


def test_png_encoding_runs_outside_io_lock(monkeypatch, tmp_path):
    executor, _dpy, _root = _make_executor(tmp_path, width=64, height=48)
    save_entered = threading.Event()
    allow_save_finish = threading.Event()
    lock_held_during_save: list[bool] = []
    real_save = Image.Image.save

    def instrumented_save(self, fp, format=None, **params):
        lock_held_during_save.append(executor._io_lock.locked())
        save_entered.set()
        allow_save_finish.wait(timeout=2.0)
        return real_save(self, fp, format=format, **params)

    monkeypatch.setattr(Image.Image, "save", instrumented_save)

    result: list[tuple[bytes, int, int]] = []
    worker = threading.Thread(target=lambda: result.append(executor.capture()))
    worker.start()

    assert save_entered.wait(timeout=2.0)
    # 锁已在 PNG 编码前释放，紧急操作（如 release_all_keys / close）可立即获取 _io_lock
    assert executor._io_lock.acquire(blocking=False)
    executor._io_lock.release()

    allow_save_finish.set()
    worker.join(timeout=2.0)
    assert not worker.is_alive()
    assert lock_held_during_save == [False]
    assert len(result) == 1 and result[0][1:] == (64, 48)


@dataclass(frozen=True)
class CaptureBenchmarkResult:
    label: str
    frames: int
    mean_ms: float
    p95_ms: float
    png_bytes: int
    geometry_calls: int


def benchmark_capture(
    tmp_path,
    *,
    label: str,
    bgrx: bytes,
    width: int = 1024,
    height: int = 680,
    frames: int = 30,
    png_compress_level: int = 1,
    simulate_uncached_geometry: bool = False,
) -> CaptureBenchmarkResult:
    xauth = tmp_path / f"Xauthority-{label}"
    xauth.write_bytes(b"cookie")
    executor = GuardedX11Executor(":99", str(xauth), png_compress_level=png_compress_level)
    root = _FakeRoot(width, height, bgrx)
    dpy = _FakeDisplay(root)
    executor._dpy = dpy

    # 预热一帧（不计入统计）
    executor.capture()
    root.geometry_calls = 0

    latencies_ms: list[float] = []
    last_size = 0
    for _ in range(frames):
        if simulate_uncached_geometry:
            executor._cached_geometry = None
        start = time.perf_counter()
        png, w, h = executor.capture()
        latencies_ms.append((time.perf_counter() - start) * 1000.0)
        assert (w, h) == (width, height)
        last_size = len(png)

    ordered = sorted(latencies_ms)
    p95_idx = int(0.95 * (len(ordered) - 1))
    return CaptureBenchmarkResult(
        label=label,
        frames=frames,
        mean_ms=statistics.mean(latencies_ms),
        p95_ms=ordered[p95_idx],
        png_bytes=last_size,
        geometry_calls=root.geometry_calls,
    )


def test_capture_before_and_after_benchmark(tmp_path):
    """30 帧 1024x680 基准：记录优化前（level=6 + 每帧查几何）与优化后（level=1 + 几何缓存）的延迟与体积。"""
    ui_bgrx = _make_synthetic_ui_image(1024, 680).tobytes("raw", "BGRX")
    hi_bgrx = _make_high_entropy_bgrx(1024, 680)

    before_ui = benchmark_capture(
        tmp_path,
        label="before-ui",
        bgrx=ui_bgrx,
        png_compress_level=6,
        simulate_uncached_geometry=True,
    )
    after_ui = benchmark_capture(
        tmp_path,
        label="after-ui",
        bgrx=ui_bgrx,
        png_compress_level=1,
        simulate_uncached_geometry=False,
    )
    before_hi = benchmark_capture(
        tmp_path,
        label="before-high-entropy",
        bgrx=hi_bgrx,
        png_compress_level=6,
        simulate_uncached_geometry=True,
    )
    after_hi = benchmark_capture(
        tmp_path,
        label="after-high-entropy",
        bgrx=hi_bgrx,
        png_compress_level=1,
        simulate_uncached_geometry=False,
    )

    assert before_ui.geometry_calls == 30 and after_ui.geometry_calls == 0
    assert before_hi.geometry_calls == 30 and after_hi.geometry_calls == 0
    assert after_ui.png_bytes > 0 and after_hi.png_bytes > 0
    assert after_ui.mean_ms > 0 and after_hi.mean_ms > 0
    assert after_ui.p95_ms >= after_ui.mean_ms * 0.5
    assert after_hi.p95_ms >= after_hi.mean_ms * 0.5
