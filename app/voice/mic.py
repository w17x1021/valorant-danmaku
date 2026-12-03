"""麦克风采集（我用来说话的那一路），和环回采集分开。

V1.1：改用 audio_backend（sounddevice 优先）。原来直接用 soundcard，
在不支持 WAVE_FORMAT_EXTENSIBLE 的设备上会抛裸 AssertionError，
表现为「麦克风完全没反应」。
"""
from __future__ import annotations

import queue
import threading
import time

import numpy as np

from .audio_backend import Recorder, rms

TARGET_RATE = 16000
BLOCK_SECONDS = 0.1


def list_microphones() -> list[str]:
    from .audio_backend import list_input_names
    try:
        return list_input_names()
    except Exception:  # noqa: BLE001
        return []


class MicCapture(threading.Thread):
    def __init__(self, cfg, out: queue.Queue, stop: threading.Event):
        super().__init__(daemon=True, name="mic-capture")
        self.cfg = cfg
        self.out = out
        self.stop = stop
        self.status = "starting"
        self.error = ""
        self.level = 0.0
        self.peak = 0.0
        self.device = ""
        self.backend = ""
        self.samplerate = 0
        self.blocks = 0
        self._paused = threading.Event()

    def pause(self, flag: bool) -> None:
        self._paused.set() if flag else self._paused.clear()

    # ------------------------------------------------------------------
    def run(self) -> None:
        while not self.stop.is_set():
            rec = Recorder(getattr(self.cfg, "mic_device", None), BLOCK_SECONDS)
            try:
                rec.open()
            except Exception as exc:  # noqa: BLE001
                self.status = "error"
                self.error = f"{type(exc).__name__}: {exc}"[:200]
                rec.close()
                time.sleep(2.0)
                continue

            self.device = rec.name
            self.backend = rec.backend
            self.samplerate = rec.samplerate
            self.status = "running"
            self.error = ""
            try:
                while not self.stop.is_set():
                    if self._paused.is_set():
                        rec.skip(BLOCK_SECONDS)
                        continue
                    chunk = rec.read_block(BLOCK_SECONDS)
                    self.blocks += 1
                    self.level = rms(chunk)
                    self.peak = float(np.max(np.abs(chunk))) if chunk.size else 0.0
                    self.out.put(chunk)
            except Exception as exc:  # noqa: BLE001
                self.status = "error"
                self.error = f"{type(exc).__name__}: {exc}"[:200]
            finally:
                rec.close()
            if self.status == "error":
                time.sleep(2.0)

    # ------------------------------------------------------------------
    def describe(self) -> str:
        if self.status == "error":
            return f"麦克风出错：{self.error[:90]}"
        if self.status != "running":
            return "麦克风启动中…"
        return f"{self.device}（{self.backend} {self.samplerate}Hz）"
