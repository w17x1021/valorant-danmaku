"""弹幕/字幕置顶策略：只在游戏全屏时保持置顶，切到浏览器等窗口自动退后。

为什么要这个：弹幕窗口用 WS_EX_TOPMOST 强制置顶，如果不加判断，
用户切到浏览器看视频时弹幕会盖在浏览器上面。
游戏（VALORANT 等）通常全屏或无边框全屏运行，所以用「前台窗口是否全屏」判断。
"""
from __future__ import annotations

import ctypes

u32 = ctypes.windll.user32


def _foreground_hwnd() -> int:
    return u32.GetForegroundWindow()


def _window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    try:
        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]
        r = RECT()
        if u32.GetWindowRect(hwnd, ctypes.byref(r)):
            return r.left, r.top, r.right, r.bottom
    except Exception:  # noqa: BLE001
        pass
    return None


def is_fullscreen(hwnd: int) -> bool:
    """判断一个窗口是否全屏（覆盖整个屏幕 ±2px 容差）。"""
    rect = _window_rect(hwnd)
    if not rect:
        return False
    x1, y1, x2, y2 = rect
    w = x2 - x1
    h = y2 - y1
    if w < 100 or h < 100:
        return False
    sx = u32.GetSystemMetrics(0)      # 屏幕宽
    sy = u32.GetSystemMetrics(1)      # 屏幕高
    return abs(w - sx) <= 4 and abs(h - sy) <= 4


def game_in_foreground(our_hwnds: set[int] | None = None) -> bool:
    """判断前台是否是游戏（全屏窗口）。

    our_hwnds: 我们自己的窗口 hwnd 集合（面板/设置/我说的话等），
    这些窗口激活时也算「应该置顶」（用户在配置时弹幕应该还在）。
    """
    hwnd = _foreground_hwnd()
    if not hwnd:
        return False
    if our_hwnds and hwnd in our_hwnds:
        return True
    return is_fullscreen(hwnd)


def is_our_window_foreground(our_hwnds: set[int]) -> bool:
    """前台窗口是否是我们自己的某个窗口（面板/设置/引擎等）。"""
    hwnd = _foreground_hwnd()
    return bool(hwnd and hwnd in our_hwnds)
