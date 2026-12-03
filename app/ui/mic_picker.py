"""麦克风选择器：列出所有输入设备，逐个显示实时电平，当场挑出能用的那个。

为什么要这个：Windows 里麦克风可能「不静音、音量 100%」但实际没信号
（驱动/接口/物理静音键）。光看系统设置看不出来，必须实测电平。
"""
from __future__ import annotations

import threading
import tkinter as tk

from ..config import Config
from .theme import (ACCENT, ACCENT_TEXT, BG, BORDER, CARD, CARD_SOFT, DANGER, FONT,
                    GREEN, TEXT, TEXT_DIM, TEXT_FAINT, YELLOW, round_poly)
from .widgets import RoundButton, RoundedWindow, label

WIDTH, HEIGHT = 560, 520
BAR_MAX = 0.06          # 电平条满格对应的 RMS


class LevelBar(tk.Canvas):
    def __init__(self, master, width: int = 300, height: int = 14, bg: str = CARD):
        super().__init__(master, width=width, height=height, bg=bg,
                         highlightthickness=0, bd=0)
        self._cw, self._ch = width, height
        self._frac = 0.0
        self.bind("<Configure>", self._draw)

    def set(self, frac: float) -> None:
        self._frac = max(0.0, min(1.0, frac))
        self._draw()

    def _draw(self, _ev=None) -> None:
        self.delete("all")
        w = self.winfo_width() or self._cw
        h = self.winfo_height() or self._ch
        round_poly(self, 0, 0, w, h, h / 2, fill=CARD_SOFT, outline="")
        if self._frac <= 0:
            return
        color = GREEN if self._frac > 0.12 else (YELLOW if self._frac > 0.03 else DANGER)
        round_poly(self, 0, 0, max(h, w * self._frac), h, h / 2, fill=color, outline="")


class MicPicker(RoundedWindow):
    def __init__(self, master, app):
        self.app = app
        self.cfg: Config = app.cfg
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._level = 0.0
        self._peak = 0.0
        self._status = "选一个设备，然后对着麦克风说话"
        self._alive = True
        super().__init__(master, "选择麦克风", WIDTH, HEIGHT, on_close=self._close,
                         bg_fill=BG)
        self._build()
        self._refresh_devices()
        self._tick()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        body = tk.Frame(self.body, bg=BG)
        body.pack(fill="both", expand=True, padx=16, pady=10)

        head = tk.Frame(body, bg=BG)
        head.pack(fill="x")
        label(head, "选择麦克风", size=12, color=TEXT, bold=True, bg=BG).pack(side="left")
        self.hint = label(head, "", size=8, color=TEXT_FAINT, bg=BG)
        self.hint.pack(side="right")

        label(body, "对着麦克风说话，绿色条会动；哪个设备能收到你的声音就用哪个。",
              size=8, color=TEXT_FAINT, bg=BG, wraplength=WIDTH - 50,
              justify="left").pack(anchor="w", pady=(2, 8))

        list_wrap = tk.Frame(body, bg=CARD, highlightbackground=BORDER,
                             highlightthickness=1)
        list_wrap.pack(fill="both", expand=True)
        self.listbox = tk.Listbox(list_wrap, bg=CARD, fg=TEXT, bd=0,
                                  highlightthickness=0, font=(FONT, 9),
                                  selectbackground="#e4f4fc", selectforeground=ACCENT_TEXT,
                                  activestyle="none")
        self.listbox.pack(fill="both", expand=True, padx=8, pady=6)
        self.listbox.bind("<<ListboxSelect>>", self._on_pick)

        meter = tk.Frame(body, bg=BG)
        meter.pack(fill="x", pady=(10, 0))
        self.bar = LevelBar(meter, width=320, height=14, bg=BG)
        self.bar.pack(side="left")
        self.level_lbl = label(meter, "0.0000", size=9, color=TEXT_DIM, bg=BG)
        self.level_lbl.pack(side="left", padx=(10, 0))

        self.status = label(body, self._status, size=9, color=TEXT_DIM, bg=BG,
                            wraplength=WIDTH - 50, justify="left")
        self.status.pack(anchor="w", pady=(8, 0))

        foot = tk.Frame(body, bg=BG)
        foot.pack(fill="x", pady=(10, 0))
        RoundButton(foot, "刷新设备", command=self._refresh_devices, width=92,
                    height=32, kind="ghost", bg=BG).pack(side="left")
        RoundButton(foot, "使用这个麦克风", command=self._apply, width=140,
                    height=32, kind="primary", bg=BG).pack(side="left", padx=(8, 0))
        RoundButton(foot, "打开声音设置", command=self.app.open_sound_settings,
                    width=118, height=32, kind="ghost", bg=BG).pack(side="left", padx=(8, 0))
        RoundButton(foot, "关闭", command=self._close, width=76, height=32,
                    kind="ghost", bg=BG).pack(side="right")

    # ------------------------------------------------------------------
    def _refresh_devices(self) -> None:
        from ..voice.audio_backend import list_input_devices
        self.listbox.delete(0, "end")
        self._devices = list_input_devices()
        for d in self._devices:
            self.listbox.insert("end", f"{d.name}    〔{d.backend} · {d.samplerate}Hz〕")
        self.hint.configure(text=f"共 {len(self._devices)} 个输入设备")
        current = (self.cfg.mic_device or "").strip()
        for i, d in enumerate(self._devices):
            if current and (d.name == current or current in d.name):
                self.listbox.selection_set(i)
                self._start_monitor(d)
                break
        else:
            if self._devices:
                self.listbox.selection_set(0)
                self._start_monitor(self._devices[0])

    def _on_pick(self, _ev=None) -> None:
        sel = self.listbox.curselection()
        if not sel or sel[0] >= len(self._devices):
            return
        self._start_monitor(self._devices[sel[0]])

    def _start_monitor(self, device) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self._stop = threading.Event()
        stop = self._stop
        self._level = 0.0
        self._peak = 0.0
        self._status = f"正在监听：{device.name}"

        def run() -> None:
            from ..voice.audio_backend import Recorder, rms
            import numpy as np
            rec = Recorder(device.name, seconds=0.1)
            try:
                rec.open()
            except Exception as exc:  # noqa: BLE001
                self._status = f"打不开：{type(exc).__name__}: {exc}"[:90]
                return
            self._status = f"正在监听：{rec.name}（{rec.backend} {rec.samplerate}Hz）"
            try:
                while not stop.is_set():
                    chunk = rec.read_block(0.1)
                    level = rms(chunk)
                    self._level = 0.85 * self._level + 0.15 * level if level else level
                    self._peak = max(self._peak, float(np.max(np.abs(chunk))) if chunk.size else 0.0)
            except Exception as exc:  # noqa: BLE001
                self._status = f"录音中断：{type(exc).__name__}: {exc}"[:90]
            finally:
                rec.close()

        self._thread = threading.Thread(target=run, daemon=True, name="mic-monitor")
        self._thread.start()

    # ------------------------------------------------------------------
    def _tick(self) -> None:
        if not self._alive:
            return
        try:
            self.bar.set(self._level / BAR_MAX)
            self.level_lbl.configure(text=f"{self._level:.4f}")
            text = self._status
            if self._peak > 0.02:
                text += "   ✅ 有声音"
            elif self._peak > 0.003:
                text += "   ⚠️ 只有微弱信号"
            self.status.configure(text=text)
            self.after(150, self._tick)
        except tk.TclError:
            self._alive = False

    def _apply(self) -> None:
        sel = self.listbox.curselection()
        if not sel or sel[0] >= len(self._devices):
            return
        name = self._devices[sel[0]].name
        self.cfg.mic_device = name
        self.cfg.save()
        try:
            self.app.restart_selftalk()
        except Exception:  # noqa: BLE001
            pass
        toast = getattr(self.app, "toast", None)
        if callable(toast):
            toast(f"麦克风已切换：{name[:16]}")
        self._close()

    def _close(self) -> None:
        self._alive = False
        self._stop.set()
        self.destroy()
