"""Tkinter 控制窗调色板 WCAG 2.2 对比度回归测试（无头运行，不创建 tk.Tk）。"""

from __future__ import annotations

import re

import pytest

from collab_os.control_window import _BUTTON_COLORS, _STATE_COLORS
from collab_os.models import ControlState

_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_WCAG_AA_NORMAL_TEXT_RATIO = 4.5


def _relative_luminance(hex_color: str) -> float:
    assert _HEX_COLOR_RE.match(hex_color), f"无效的十六进制颜色值: {hex_color!r}"
    r = int(hex_color[1:3], 16) / 255.0
    g = int(hex_color[3:5], 16) / 255.0
    b = int(hex_color[5:7], 16) / 255.0

    def _linearize(channel: float) -> float:
        if channel <= 0.04045:
            return channel / 12.92
        return ((channel + 0.055) / 1.055) ** 2.4

    return 0.2126 * _linearize(r) + 0.7152 * _linearize(g) + 0.0722 * _linearize(b)


def _contrast_ratio(color_a: str, color_b: str) -> float:
    l1 = _relative_luminance(color_a)
    l2 = _relative_luminance(color_b)
    lighter, darker = (l1, l2) if l1 >= l2 else (l2, l1)
    return (lighter + 0.05) / (darker + 0.05)


@pytest.mark.parametrize("state", list(ControlState))
def test_state_colors_meet_wcag_aa_contrast(state: ControlState) -> None:
    assert state.value in _STATE_COLORS
    bg, fg = _STATE_COLORS[state.value]
    ratio = _contrast_ratio(fg, bg)
    assert ratio >= _WCAG_AA_NORMAL_TEXT_RATIO, (
        f"_STATE_COLORS[{state.value!r}] ({fg} on {bg}) contrast {ratio:.2f}:1 < 4.5:1"
    )


def test_button_colors_cover_all_action_buttons_and_reuse_accessible_amber() -> None:
    assert set(_BUTTON_COLORS) == {"start", "takeover", "handback", "stop"}
    assert _BUTTON_COLORS["takeover"]["bg"] == "#B45309"
    assert _BUTTON_COLORS["takeover"]["bg"] == _STATE_COLORS[ControlState.HANDOFF_PENDING.value][1]
    assert _BUTTON_COLORS["takeover"]["fg"] == "#FFFFFF"


@pytest.mark.parametrize("button_key", ["start", "takeover", "handback", "stop"])
def test_button_colors_meet_wcag_aa_contrast(button_key: str) -> None:
    palette = _BUTTON_COLORS[button_key]
    normal_ratio = _contrast_ratio(palette["fg"], palette["bg"])
    assert normal_ratio >= _WCAG_AA_NORMAL_TEXT_RATIO, (
        f"_BUTTON_COLORS[{button_key!r}] normal ({palette['fg']} on {palette['bg']}) "
        f"contrast {normal_ratio:.2f}:1 < 4.5:1"
    )

    active_ratio = _contrast_ratio(palette["activeforeground"], palette["activebackground"])
    assert active_ratio >= _WCAG_AA_NORMAL_TEXT_RATIO, (
        f"_BUTTON_COLORS[{button_key!r}] active ({palette['activeforeground']} on {palette['activebackground']}) "
        f"contrast {active_ratio:.2f}:1 < 4.5:1"
    )
