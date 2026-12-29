"""Pixel centers are physical. The visible rectangle is in Qt logical units."""

import math
import subprocess
import sys

import pytest

from collab_os.ui.viewport import ViewportTransform


def test_import_without_qt():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
sys.modules["PySide6"] = None
from collab_os.ui.viewport import ViewportTransform
assert ViewportTransform.from_dpr(1, 1, 1).map_point(0, 0) == (0.5, 0.5)
""",
        ],
        check=True,
    )


@pytest.mark.parametrize(
    "dpr,logical", [(1, (1024, 680)), (1.25, (820, 544)), (1.5, (683, 454)), (2, (512, 340))]
)
def test_device_pixel_ratio(dpr, logical):
    transform = ViewportTransform.from_dpr(1024, 680, dpr)
    assert transform.logical_size == logical
    for x, y in [(0, 0), (512, 340), (1023, 679), (203, 91)]:
        px, py = transform.map_point(x, y)
        assert (px * dpr, py * dpr) == pytest.approx((x + 0.5, y + 0.5))
        assert 0 <= px < logical[0] and 0 <= py < logical[1]


def test_nonuniform_scale_and_margins():
    t = ViewportTransform(800, 600, 21, 31, 400, 150)
    assert t.map_point(0, 0) == (21.25, 31.125)
    assert t.map_point(799, 599) == (420.75, 180.875)


@pytest.mark.parametrize(
    "dpr,opaque,glass",
    [
        (1, (1042, 746), (1070, 774)),
        (1.25, (838, 610), (866, 638)),
        (2, (530, 406), (558, 434)),
    ],
)
def test_frameless_shell_reserves_one_hud_and_optional_shadow(dpr, opaque, glass):
    transform = ViewportTransform.from_dpr(1024, 680, dpr)
    assert transform.window_size(glass=False) == opaque
    assert transform.window_size(glass=True) == glass
    # Neither the title nor the shadow may shift the overlay inside the viewport.
    assert transform.map_point(0, 0) == (0.5 / dpr, 0.5 / dpr)


@pytest.mark.parametrize("dpr", [1, 1.25, 1.5, 2])
def test_scrolled_overlay_clips_in_logical_units(dpr):
    t = ViewportTransform.from_dpr(1024, 680, dpr, scroll_x=40, scroll_y=20)
    first = int(40 * dpr), int(20 * dpr)
    assert t.visible_point(*first, 300, 200) == pytest.approx((0.5 / dpr, 0.5 / dpr))
    assert t.visible_point(first[0] - 1, first[1], 300, 200) is None
    assert t.visible_point(first[0], first[1] - 1, 300, 200) is None
    assert t.visible_point(int(340 * dpr), first[1], 300, 200) is None
    assert t.visible_point(first[0], int(220 * dpr), 300, 200) is None
    assert t.visible_point(*first, 0, 0) is None


@pytest.mark.parametrize("x,y", [(-1, 0), (0, -1), (1024, 0), (0, 680), (True, 0), (0, 0.5), (None, 1)])
def test_reject_out_of_bounds(x, y):
    with pytest.raises(ValueError):
        ViewportTransform.from_dpr(1024, 680, 1).map_point(x, y)


@pytest.mark.parametrize("bad", [0, -1, math.inf, math.nan])
def test_reject_invalid_dimensions(bad):
    with pytest.raises(ValueError):
        ViewportTransform.from_dpr(1024, 680, bad)
    with pytest.raises(ValueError):
        ViewportTransform(bad, 1, 0, 0, 1, 1)
    with pytest.raises(ValueError):
        ViewportTransform(1, 1, 0, 0, 1, bad)


def test_reject_nonfinite_offsets():
    with pytest.raises(ValueError):
        ViewportTransform.from_dpr(1024, 680, 1, scroll_x=math.inf)
