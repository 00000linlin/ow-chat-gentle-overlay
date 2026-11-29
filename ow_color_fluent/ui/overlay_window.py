"""Desktop chat HUD and its alignment controls."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import re
import sys
import tkinter as tk
import tkinter.font as tkfont
from concurrent.futures import Future
from pathlib import Path
from typing import Callable

import numpy as np

from ..core.config import DEEPSEEK_API_KEY, PREFETCH_ENABLED, PREFETCH_INTERVAL_MS
from ..runtime.async_runtime import AsyncRuntime
from ..services.api_client import OWColorFluentApiClient, encode_capture, grab_region
from .app_icon import apply_app_icon
from .display_layout import (
    Display, Rect, aspect_profile, covered_by_displays, default_region, display_at, fit,
    fit_game_region, hud_scale, relative_region, restore_region,
)

if sys.platform == "win32":
    from . import windows_display as native
else:
    native = None

try:
    import keyboard
except ImportError:
    keyboard = None

LOG = logging.getLogger(__name__)
CAPTURE_KEY = os.getenv("HOTKEY_CAPTURE", "f8")
LOCK_KEY = os.getenv("HOTKEY_TOGGLE_LOCK", "f9")
CAPTURE_DELAY = max(0, int(os.getenv("CAPTURE_HIDE_DELAY_MS", "35")))
BG, BAR, BUTTON = "#101722", "#1a2534", "#29394c"
TEXT, MUTED, ACCENT = "#eef3fb", "#b2bfd1", "#ff9c48"
PREVIEW = "[队伍] Ana: 等大招准备好再集合。\n[比赛] Tracer: 下一回合见。\n[小队] Mercy: 我在左侧高台。"
CHANNEL_COLOR = {
    "队伍": "#63d9ff", "团队": "#63d9ff", "隊伍": "#63d9ff", "team": "#63d9ff",
    "比赛": "#ffb472", "比賽": "#ffb472", "全体": "#ffb472", "match": "#ffb472", "all": "#ffb472",
    "小队": "#90eac0", "小隊": "#90eac0", "组队": "#90eac0", "group": "#90eac0", "party": "#90eac0",
    "密语": "#d8acff", "密語": "#d8acff", "whisper": "#d8acff",
}
CHANNEL_PREFIX = re.compile(r"^(?:\[([^\]]+)\]|【([^】]+)】)")


class OverlayWindow(tk.Tk):
    def __init__(self) -> None:
        if native:
            native.enable_dpi_awareness()
        super().__init__()
        self.title("OW Chat · 客观改写")
        self.configure(bg=BG)
        self.overrideredirect(True)
        self.attributes("-topmost", True)

        self._runtime = AsyncRuntime()
        self._api_client = OWColorFluentApiClient()
        self._events: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._hotkeys = []
        self._closing = False
        self._locked = False
        self._opacity: float | None = None
        self._generation = 0
        self._queued_refresh = False
        self._capturing = False
        self._capture_timer: str | None = None
        self._auto_timer: str | None = None
        self._future: Future | None = None
        self._last_signature: str | None = None
        self._drag: tuple[bool, int, int, Rect] | None = None
        self._scale_key: tuple[float, int] | None = None
        self._layout_job: str | None = None
        self._result = ""
        self._status = ""
        self._settings_path = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "OWChatGentleOverlay" / "layout.json"
        settings = self._load_settings()
        regions = settings.get("regions")
        self._regions = regions if isinstance(regions, dict) else {}
        self._follow_game = bool(native and settings.get("follow_game") is True)
        game_regions = settings.get("game_regions")
        self._game_regions = game_regions if isinstance(game_regions, dict) else {}
        self._legacy_game_region = settings.get("game_region")
        self._game = None
        scale = settings.get("text_scale")
        self._text_scale = scale if type(scale) in (int, float) and 75 <= scale <= 175 else 100

        self._displays = self._read_displays()
        self._display = next((d for d in self._displays if d.device == settings.get("display")),
                             self._displays[0])
        self._ui_font = tkfont.Font(family="Segoe UI", size=-12, weight="bold")
        self._title_font = tkfont.Font(family="Segoe UI", size=-16, weight="bold")
        self._chat_font = tkfont.Font(family="Segoe UI", size=-16)
        self._build_ui()
        self.geometry("440x220")
        self.update_idletasks()
        self._place(self._saved_region())
        self._sync_game()
        apply_app_icon(self)
        self._apply_mode()
        self.bind("<Configure>", self._request_layout)
        self._register_hotkeys()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(300, self._check_display)
        if native:
            self.after(150, self._poll_game)
        self.after(25, self._poll_hotkeys)

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)
        self._accent = tk.Frame(self, bg=ACCENT, height=2)
        self._accent.grid(row=0, column=0, sticky="ew")

        self._header = tk.Frame(self, bg=BAR)
        self._header.grid(row=1, column=0, sticky="ew")
        self._title = tk.Label(self._header, text="聊天改写", font=self._title_font,
                               bg=BAR, fg=TEXT)
        self._title.pack(side="left", padx=8, pady=2)
        self._close = self._button(self._header, "×", self._on_close)
        self._close.pack(side="right", padx=4, pady=2)
        self._follow_btn = self._button(self._header, "跟随游戏", self._toggle_follow)
        self._back = self._button(self._header, "返回设置", self._unlock)

        self._settings = tk.Frame(self, bg=BG)
        self._settings.grid(row=2, column=0, sticky="ew", padx=6, pady=(4, 0))
        for index in range(3):
            self._settings.grid_columnconfigure(index, weight=1, uniform="controls")
        self._monitor_btn = self._button(self._settings, "显示器", self._next_display)
        self._monitor_btn.grid(row=0, column=0, sticky="ew", padx=2, pady=2)
        self._button(self._settings, "重置位置", self._reset_region).grid(
            row=0, column=1, sticky="ew", padx=2, pady=2)
        self._button(self._settings, "启用遮布", self._toggle_lock, primary=True).grid(
            row=0, column=2, sticky="ew", padx=2, pady=2)
        self._button(self._settings, "缩小字幕 −", lambda: self._zoom(-10)).grid(
            row=1, column=0, sticky="ew", padx=2, pady=2)
        self._zoom_btn = self._button(self._settings, "100%", lambda: self._zoom(reset=True))
        self._zoom_btn.grid(row=1, column=1, sticky="ew", padx=2, pady=2)
        self._button(self._settings, "放大字幕 +", lambda: self._zoom(10)).grid(
            row=1, column=2, sticky="ew", padx=2, pady=2)

        self._chat = tk.Text(
            self, bg=BG, fg=TEXT, wrap="word", font=self._chat_font, relief="flat",
            width=1, height=1, borderwidth=0, highlightthickness=0, cursor="arrow",
            state="disabled", takefocus=False,
        )
        self._chat.grid(row=3, column=0, sticky="nsew")
        self._chat.tag_configure("status", foreground=MUTED)
        for color in set(CHANNEL_COLOR.values()):
            self._chat.tag_configure(color, foreground=color)

        self._footer = tk.Frame(self, bg=BAR)
        self._footer.grid(row=4, column=0, sticky="ew")
        self._info = tk.Label(self._footer, text="", bg=BAR, fg=MUTED, font=self._ui_font, anchor="w")
        self._info.pack(side="left", fill="x", expand=True, padx=8)
        self._grip = tk.Label(self._footer, text="◢", bg=BAR, fg=ACCENT, font=self._title_font,
                              cursor="size_nw_se")
        self._grip.pack(side="right", padx=6)
        self._button(self._footer, "改写", self.trigger_capture).pack(side="right")
        for widget in (self._title, self._header, self._grip):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._move_drag)
            widget.bind("<ButtonRelease-1>", self._end_drag)
        for key, dx, dy in (("Left", -1, 0), ("Right", 1, 0), ("Up", 0, -1), ("Down", 0, 1)):
            self.bind(f"<Alt-{key}>", lambda _event, x=dx, y=dy: self._nudge(x, y))

    def _button(
        self, parent: tk.Misc, label: str, command: Callable[[], None], primary: bool = False
    ) -> tk.Button:
        return tk.Button(
            parent, text=label, command=command, font=self._ui_font,
            bg=ACCENT if primary else BUTTON, fg=BG if primary else TEXT,
            activebackground=ACCENT, activeforeground=BG, relief="flat",
            borderwidth=0, highlightthickness=0, padx=4, pady=0, cursor="hand2",
        )

    def _load_settings(self) -> dict:
        try:
            value = json.loads(self._settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _save_settings(self, region: Rect | None = None) -> None:
        if region is not None:
            if self._game:
                bounds = self._game.bounds
                self._game_regions[aspect_profile(bounds)] = relative_region(region, bounds)
            else:
                self._regions[self._display.device] = relative_region(region, self._display.bounds)
        try:
            self._settings_path.parent.mkdir(parents=True, exist_ok=True)
            data = dict(
                display=self._display.device, regions=self._regions, text_scale=self._text_scale,
                follow_game=self._follow_game, game_regions=self._game_regions,
            )
            if self._legacy_game_region is not None:
                data["game_region"] = self._legacy_game_region
            temporary = self._settings_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(data), encoding="utf-8")
            temporary.replace(self._settings_path)
        except OSError:
            LOG.warning("Unable to save overlay layout", exc_info=True)

    def _read_displays(self) -> list[Display]:
        if native:
            try:
                displays = native.list_displays()
                if displays:
                    return displays
            except (OSError, native.WindowError):
                LOG.warning("Unable to enumerate displays", exc_info=True)
        return [Display("primary", Rect(0, 0, self.winfo_screenwidth(), self.winfo_screenheight()), True)]

    def _region(self) -> Rect:
        if native:
            return native.window_region(self)
        return Rect(self.winfo_rootx(), self.winfo_rooty(), self.winfo_width(), self.winfo_height())

    def _pointer(self) -> tuple[int, int]:
        if native:
            return native.cursor_position()
        return self.winfo_pointerxy()

    def _saved_region(self) -> Rect:
        return restore_region(self._regions.get(self._display.device), self._display.bounds)

    def _game_region(self, bounds: Rect) -> Rect | None:
        profile = aspect_profile(bounds)
        calibration = self._game_regions.get(profile, self._legacy_game_region)
        return fit_game_region(restore_region(calibration, bounds), bounds, self._displays)

    def _placement_bounds(self) -> Rect:
        return self._game.bounds if self._game else self._display.bounds

    def _fit_region(self, region: Rect) -> Rect:
        if self._game:
            return fit_game_region(region, self._game.bounds, self._displays) or self._region()
        return fit(region, self._display.bounds)

    def _place(self, region: Rect) -> None:
        if native:
            native.place_window(self, region)
        else:
            self.geometry(f"{region.width}x{region.height}+{region.x}+{region.y}")

    def _check_display(self) -> None:
        displays = self._read_displays()
        if displays != self._displays:
            self._displays = displays
            self._display = next((d for d in displays if d.device == self._display.device), displays[0])
            if native:
                self._sync_game(force=True)
            else:
                self._change_region(self._saved_region(), remember=False)
        elif not self._capturing:
            self._size_ui()
        self.after(750, self._check_display)

    def _toggle_follow(self) -> None:
        if not native or self._locked or self._drag is not None:
            return
        self._follow_game = not self._follow_game
        self._sync_game(force=True)
        self._save_settings()

    def _poll_game(self) -> None:
        if self._follow_game:
            self._sync_game()
            self._update_opacity()
        self.after(150, self._poll_game)

    def _sync_game(self, *, force: bool = False) -> None:
        if not native or (self._drag is not None and not force):
            return
        game = native.find_game_window(self._game) if self._follow_game else None
        region = self._game_region(game.bounds) if game else None
        if region is None:
            game = None
        if game == self._game and not force:
            return
        self._game = game
        if game and self._legacy_game_region is not None:
            self._game_regions.setdefault(aspect_profile(game.bounds), self._legacy_game_region)
            self._legacy_game_region = None
        self._drag = None
        self._invalidate_capture()
        self._place(region or self._saved_region())
        self._apply_mode()
        self._schedule_auto()

    def _update_opacity(self) -> None:
        alpha = 1.0 if self._locked else 0.84
        if self._capturing:
            alpha = 0.0
        elif self._locked and self._follow_game and native:
            overlay = native.window_handle(self)
            if not self._game or native.foreground_window() not in (self._game.handle, overlay):
                alpha = 0.0
        if alpha != self._opacity:
            self.attributes("-alpha", alpha)
            self._opacity = alpha

    def _can_capture(self) -> bool:
        if not self._follow_game or not native:
            return True
        if not self._game or native.foreground_window() != self._game.handle:
            return False
        try:
            region = self._region()
            return (
                native.client_region(self._game.handle) == self._game.bounds
                and region.overlap(self._game.bounds) == region
                and covered_by_displays(region, self._displays)
            )
        except native.WindowError:
            return False

    def _size_ui(self) -> None:
        region = self._region()
        dpi = native.window_dpi(self) if native else 96
        screen_height = self._game.bounds.height if self._game else self._display.bounds.height
        scale = round(hud_scale(region, screen_height, dpi), 2)
        font_px = max(11, round(17 * scale * self._text_scale / 100))
        if self._scale_key != (scale, font_px):
            self._scale_key = (scale, font_px)
            self._ui_font.configure(size=-max(11, round(13 * scale)))
            self._title_font.configure(size=-max(12, round(16 * scale)))
            self._chat_font.configure(size=-font_px)
            self._chat.configure(padx=max(6, round(11 * scale)), pady=max(3, round(7 * scale)),
                                 spacing3=max(2, round(4 * scale)))
            self._accent.configure(height=max(2, round(2 * scale)))
        if not self._locked:
            index = self._displays.index(self._display) + 1
            self._monitor_btn.configure(text=f"显示器 {index}/{len(self._displays)}",
                                        state="disabled" if self._game else "normal")
            state = "跟随游戏" if not self._follow_game else "已跟随" if self._game else "等待游戏"
            self._follow_btn.configure(text=state)
            self._zoom_btn.configure(text=f"字幕 {self._text_scale:g}%")
            detail = aspect_profile(self._game.bounds) if self._game else f"{dpi / 96:.0%}"
            self._info.configure(text=f"{region.width}×{region.height}  ·  {detail}")

    def _request_layout(self, event: tk.Event) -> None:
        if event.widget is self and self._layout_job is None:
            self._layout_job = self.after_idle(self._resize_ui)

    def _resize_ui(self) -> None:
        self._layout_job = None
        if not self._closing and not self._capturing:
            self._size_ui()

    def _next_display(self) -> None:
        if self._game or len(self._displays) < 2:
            return
        self._display = self._displays[(self._displays.index(self._display) + 1) % len(self._displays)]
        self._change_region(self._saved_region(), remember=False)

    def _reset_region(self) -> None:
        self._change_region(default_region(self._placement_bounds()))

    def _nudge(self, dx: int, dy: int) -> str:
        if not self._locked and not self._capturing and self._drag is None:
            rect = self._region()
            self._change_region(Rect(rect.x + dx, rect.y + dy, rect.width, rect.height))
        return "break"

    def _change_region(self, region: Rect, *, remember: bool = True) -> None:
        region = self._fit_region(region)
        self._invalidate_capture()
        self._place(region)
        self._save_settings(region if remember else None)
        self._apply_mode()

    def _zoom(self, step: int = 0, *, reset: bool = False) -> None:
        self._text_scale = 100 if reset else max(75, min(175, self._text_scale + step))
        self._size_ui()
        self._save_settings()

    def _start_drag(self, event: tk.Event) -> None:
        if not self._locked and not self._capturing:
            x, y = self._pointer()
            self._drag = (event.widget is self._grip, x, y, self._region())
            self._invalidate_capture()

    def _move_drag(self, _event: tk.Event) -> None:
        if self._drag is None:
            return
        resizing, x, y, start = self._drag
        px, py = self._pointer()
        if resizing:
            rect = Rect(start.x, start.y, start.width + px - x, start.height + py - y)
        else:
            if not self._game:
                self._display = display_at(self._displays, px, py)
            rect = Rect(start.x + px - x, start.y + py - y, start.width, start.height)
        self._place(self._fit_region(rect))

    def _end_drag(self, _event: tk.Event) -> None:
        if self._drag is not None:
            self._drag = None
            self._save_settings(self._region())
            self._size_ui()
            self._render()

    def _apply_mode(self) -> None:
        self._update_opacity()
        self._size_ui()
        self._title.configure(text="聊天改写" if self._locked else "聊天区域设置")
        if self._locked:
            self._settings.grid_remove()
            self._footer.grid_remove()
            self._close.pack_forget()
            self._follow_btn.pack_forget()
            self._back.pack(side="right", padx=4, pady=2)
        else:
            self._back.pack_forget()
            self._close.pack(side="right", padx=4, pady=2)
            if native:
                self._follow_btn.pack(side="right", padx=4, pady=2)
            self._settings.grid()
            self._footer.grid()
        self._render()

    def _render(self) -> None:
        self._chat.configure(state="normal")
        self._chat.delete("1.0", "end")
        if self._status:
            self._chat.insert("end", self._status + "\n", "status")
        preview = not self._locked and not self._result
        body = PREVIEW if preview else self._result
        if preview:
            self._chat.insert("end", "字幕预览\n", "status")
        for line in body.splitlines():
            match = CHANNEL_PREFIX.match(line)
            channel = (match.group(1) or match.group(2)).strip().casefold() if match else ""
            color = CHANNEL_COLOR.get(channel)
            if color:
                self._chat.insert("end", line[:match.end()] + " ", color)
                self._chat.insert("end", line[match.end():].lstrip() + "\n")
            else:
                self._chat.insert("end", line + "\n")
        self._chat.configure(state="disabled")
        self._chat.see("1.0" if preview else "end-1c")

    def _unlock(self) -> None:
        if self._locked:
            self._toggle_lock()

    def _toggle_lock(self) -> None:
        if self._drag is not None:
            return
        self._invalidate_capture()
        self._locked = not self._locked
        if self._locked and not DEEPSEEK_API_KEY:
            self._status = "请先配置 DeepSeek API Key"
        self._apply_mode()
        self._schedule_auto(delay=100)

    def _register_hotkeys(self) -> None:
        registered = set()
        if keyboard:
            for key, action in ((CAPTURE_KEY, "capture"), (LOCK_KEY, "toggle")):
                try:
                    self._hotkeys.append(keyboard.add_hotkey(key, lambda a=action: self._events.put(a)))
                    registered.add(key)
                except (OSError, ValueError):
                    LOG.warning("Could not register %s", key, exc_info=True)
        for key, action in ((CAPTURE_KEY, "capture"), (LOCK_KEY, "toggle")):
            if key not in registered and re.fullmatch(r"f(?:[1-9]|1[0-2])", key, re.IGNORECASE):
                self.bind(f"<{key.upper()}>", lambda _evt, a=action: self._events.put(a))

    def _poll_hotkeys(self) -> None:
        while not self._events.empty():
            if self._events.get_nowait() == "toggle":
                self._toggle_lock()
            else:
                self.trigger_capture()
        self.after(25, self._poll_hotkeys)

    def _invalidate_capture(self) -> None:
        self._generation += 1
        self._queued_refresh = False
        self._last_signature = None
        self._result = ""
        self._status = ""
        if self._capture_timer is not None:
            self.after_cancel(self._capture_timer)
            self._capture_timer = None
        self._capturing = False

    def _schedule_auto(self, delay: int = PREFETCH_INTERVAL_MS) -> None:
        if self._auto_timer is not None:
            self.after_cancel(self._auto_timer)
            self._auto_timer = None
        if self._locked and PREFETCH_ENABLED and DEEPSEEK_API_KEY and not self._closing:
            self._auto_timer = self.after(delay, self._auto_capture)

    def _auto_capture(self) -> None:
        self._auto_timer = None
        self.trigger_capture(force=False)

    def trigger_capture(self, *, force: bool = True) -> None:
        if self._drag is not None or self._closing:
            return
        if not DEEPSEEK_API_KEY:
            self._status = "请先配置 DeepSeek API Key"
            self._render()
            return
        if self._capturing or self._future is not None:
            self._queued_refresh |= force
            self._schedule_auto()
            return
        if not self._can_capture():
            if force and not self._locked:
                self._status = "请切到游戏，再按改写快捷键"
                self._render()
            self._schedule_auto()
            return
        region = self._region().capture_region()
        self._capturing = True
        self._update_opacity()
        self._capture_timer = self.after(CAPTURE_DELAY, self._capture_frame, region, self._generation, force)

    def _capture_frame(self, region: dict[str, int], generation: int, force: bool) -> None:
        self._capture_timer = None
        try:
            if not self._can_capture():
                self._schedule_auto()
                return
            # Restore the curtain before image fingerprinting, encoding or networking.
            frame = grab_region(region)
            if not self._can_capture():
                self._schedule_auto()
                return
        except Exception:
            LOG.warning("Unable to capture chat area", exc_info=True)
            self._status = "截取聊天区域失败"
            self._render()
            self._schedule_auto()
            return
        finally:
            self._capturing = False
            self._update_opacity()
        self._future = self._runtime.submit(self._rewrite(frame, force, self._last_signature))
        self.after(40, self._poll_rewrite, generation)

    async def _rewrite(
        self, frame: np.ndarray, force: bool, previous: str | None
    ) -> tuple[str, str | None]:
        capture = await asyncio.to_thread(encode_capture, frame)
        signature = await asyncio.to_thread(self._api_client.chat_text_fingerprint, capture)
        if not force and previous == signature:
            return signature, None
        return signature, await self._api_client.rewrite_chat_image(capture)

    def _poll_rewrite(self, generation: int) -> None:
        if self._future is None or self._closing:
            return
        if not self._future.done():
            self.after(40, self._poll_rewrite, generation)
            return
        future, self._future = self._future, None
        try:
            signature, rewritten = future.result()
        except Exception:
            LOG.warning("Unable to rewrite chat", exc_info=True)
            if generation == self._generation:
                self._status = "改写暂不可用 · F8 重试"
                self._render()
        else:
            if generation == self._generation:
                self._last_signature = signature
                if rewritten is not None:
                    self._result = rewritten
                self._status = "" if self._locked or self._result else "没有可显示的聊天"
                self._render()
        if self._queued_refresh:
            self._queued_refresh = False
            self.trigger_capture()
        else:
            self._schedule_auto()

    def _on_close(self) -> None:
        self._closing = True
        self._invalidate_capture()
        self._schedule_auto()
        if keyboard:
            for hotkey in self._hotkeys:
                try:
                    keyboard.remove_hotkey(hotkey)
                except (KeyError, ValueError):
                    LOG.debug("Hotkey was already released")
        if self._future is not None:
            self._future.cancel()
        try:
            self._runtime.submit(self._api_client.aclose()).result(timeout=1)
        except Exception:
            LOG.debug("Unable to close API client cleanly", exc_info=True)
        finally:
            self._runtime.stop()
            self.destroy()
