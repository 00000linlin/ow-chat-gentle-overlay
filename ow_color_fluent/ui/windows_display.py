"""Windows display and visible window geometry."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import tkinter as tk

import pywintypes
import win32api
import win32con
import win32gui

from .display_layout import Display, Rect

user32 = ctypes.WinDLL("user32", use_last_error=True)
WindowError = pywintypes.error
GAME_TITLES = {"overwatch", "overwatch 2", "守望先锋", "守望先锋 2", "鬥陣特攻", "鬥陣特攻 2", "オーバーウォッチ 2", "오버워치 2"}


@dataclass(frozen=True)
class GameWindow:
    handle: int
    bounds: Rect


def enable_dpi_awareness() -> None:
    for name, value in (("SetProcessDpiAwarenessContext", -4), ("SetThreadDpiAwarenessContext", -4)):
        setter = getattr(user32, name, None)
        if setter:
            setter.argtypes = [ctypes.c_void_p]
            setter.restype = ctypes.c_void_p if name.startswith("SetThread") else wintypes.BOOL
            if setter(ctypes.c_void_p(value)):
                return
    ctypes.windll.shcore.SetProcessDpiAwareness(2)


def list_displays() -> list[Display]:
    displays = []
    for handle, _, _ in win32api.EnumDisplayMonitors():
        info = win32api.GetMonitorInfo(handle)
        left, top, right, bottom = info["Monitor"]
        displays.append(
            Display(info["Device"], Rect(left, top, right - left, bottom - top),
                    bool(info["Flags"] & 1))
        )
    return sorted(displays, key=lambda item: (not item.primary, item.bounds.x, item.bounds.y))


def window_handle(window: tk.Tk) -> int:
    getter = user32.GetAncestor
    getter.argtypes = [wintypes.HWND, wintypes.UINT]
    getter.restype = wintypes.HWND
    client = window.winfo_id()
    return getter(client, 2) or client  # GA_ROOT


def cursor_position() -> tuple[int, int]:
    return win32api.GetCursorPos()


def window_dpi(window: tk.Tk) -> int:
    getter = getattr(user32, "GetDpiForWindow", None)
    if getter is None:
        return 96
    getter.argtypes = [wintypes.HWND]
    getter.restype = wintypes.UINT
    return getter(window_handle(window)) or 96


def window_region(window: tk.Tk) -> Rect:
    return client_region(window.winfo_id())


def client_region(client: int) -> Rect:
    x, y = win32gui.ClientToScreen(client, (0, 0))
    _, _, width, height = win32gui.GetClientRect(client)
    return Rect(x, y, width, height)


def foreground_window() -> int:
    return win32gui.GetForegroundWindow()


def _read_game(handle: int) -> GameWindow | None:
    if not handle:
        return None
    try:
        if (not win32gui.IsWindowVisible(handle) or win32gui.IsIconic(handle)
                or win32gui.GetWindowText(handle).strip().casefold() not in GAME_TITLES):
            return None
        bounds = client_region(handle)
        return GameWindow(handle, bounds) if bounds.width and bounds.height else None
    except WindowError:
        return None  # The game may close during enumeration.


def find_game_window(previous: GameWindow | None = None) -> GameWindow | None:
    foreground = foreground_window()
    if foreground_view := _read_game(foreground):
        return foreground_view
    if previous is not None and (previous_view := _read_game(previous.handle)):
        return previous_view
    candidates: list[GameWindow] = []

    def add_window(handle: int, _data: object) -> bool:
        if candidate := _read_game(handle):
            candidates.append(candidate)
        return True

    win32gui.EnumWindows(add_window, None)
    return max(candidates, key=lambda view: view.bounds.width * view.bounds.height, default=None)


def place_window(window: tk.Tk, rect: Rect) -> None:
    # Tk's negative geometry offsets are relative to the right/bottom screen edges.
    win32gui.SetWindowPos(
        window_handle(window), 0, rect.x, rect.y, rect.width, rect.height,
        win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE,
    )
