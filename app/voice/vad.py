"""能量 VAD：把连续的音频切成"一句一句"的片段。

要点（V1.1 重写）：
* 门限不再写死。麦克风音量千差万别（峰值 0.8 到 0.005 都见过），
  固定门限在小音量麦克风上只会截到最响的几个字，表现为「听不清」。
  这里用滑动窗口的噪声分位数（p20）和响度分位数（p90）动态算门限，
  再配一个很低的绝对下限，所以从 -- 到很小的信号都能切。
* 起止带迟滞（起 2 帧、停 6 帧），避免噪声把句子切碎。
* 切出来的片段统一归一化到 0.9 峰值，交给 ASR 时音量恒定。
"""
from __future__ import annotations

from collections import deque

import numpy as np

SR = 16000
FRAME = 480          # 30ms

ABS_FLOOR = 2e-4     # 绝对下限：比这还小就当静音（数字静音、纯底噪）
NOISE_MULT = 3.5     # 门限至少是底噪的多少倍（提高=减少噪音误触）
LOUD_RATIO = 0.08    # 至少要达到近期最响帧的 8%（降低=小声也能触发）
ONSET_FRAMES = 3     # 连续 3 帧超门限才开始，防抖
HIST_FRAMES = 150    # 滑动窗口 4.5 秒


class Segmenter:
    def __init__(self, threshold: float = 0.006, silence_ms: int = 520,
                 min_ms: int = 280, max_s: float = 14.0, preroll_ms: int = 320):
        # threshold 现在只作为「灵敏度提示」：越小越灵敏（会同时下调绝对下限）
        self.base_threshold = float(threshold)
        self.silence_frames = max(1, int(silence_ms / 30))
        self.min_frames = max(1, int(min_ms / 30))
        self.max_frames = max(self.min_frames + 1, int(max_s * 1000 / 30))
        self.preroll_frames = max(0, int(preroll_ms / 30))
        self.noise = 0.0025
        self._buf = np.zeros(0, dtype=np.float32)
        self._pre: list[np.ndarray] = []
        self._frames: list[np.ndarray] = []
        self._speaking = False
        self._silent = 0
        self._onset = 0
        self._hist: deque[float] = deque(maxlen=HIST_FRAMES)
        self.last_peak = 0.0
        self.last_rms = 0.0
        self.last_threshold = 0.0

    # ------------------------------------------------------------------
    @property
    def threshold(self) -> float:
        """当前生效的门限（动态）。"""
        if len(self._hist) < 12:
            return max(ABS_FLOOR, self.noise * NOISE_MULT)
        arr = np.fromiter(self._hist, dtype=np.float32)
        noise = float(np.percentile(arr, 20))
        loud = float(np.percentile(arr, 90))
        return max(ABS_FLOOR, noise * NOISE_MULT, loud * LOUD_RATIO)

    def push(self, samples: np.ndarray) -> list[np.ndarray]:
        self._buf = (np.concatenate([self._buf, samples.astype(np.float32)])
                     if self._buf.size else samples.astype(np.float32))
        done: list[np.ndarray] = []
        while self._buf.size >= FRAME:
            frame, self._buf = self._buf[:FRAME], self._buf[FRAME:]
            chunk = self._frame_step(frame)
            if chunk is not None:
                done.append(chunk)
        return done

    # ------------------------------------------------------------------
    def _frame_step(self, frame: np.ndarray) -> np.ndarray | None:
        rms = float(np.sqrt(np.mean(frame ** 2)))
        thr = self.threshold
        self.last_threshold = thr

        if not self._speaking:
            self.noise = 0.98 * self.noise + 0.02 * min(rms, 0.05)
            self._pre.append(frame)
            if len(self._pre) > self.preroll_frames + 2:
                self._pre.pop(0)
            self._hist.append(rms)

        if rms > thr:
            self._onset += 1
            if not self._speaking and self._onset >= ONSET_FRAMES:
                self._speaking = True
                self._frames = list(self._pre)
                self._pre.clear()
            if self._speaking:
                self._silent = 0
                self._frames.append(frame)
        else:
            self._onset = 0
            if self._speaking:
                self._frames.append(frame)
                self._silent += 1
                # 迟滞：低于门限 70% 才算真的安静下来
                if rms < thr * 0.7 and self._silent >= self.silence_frames:
                    return self._flush()

        if self._speaking and len(self._frames) >= self.max_frames:
            return self._flush()
        return None

    def _flush(self) -> np.ndarray | None:
        frames, self._frames = self._frames, []
        self._speaking = False
        self._silent = 0
        self._onset = 0
        self._pre = []
        if len(frames) < self.min_frames:
            return None
        audio = np.concatenate(frames).astype(np.float32)
        peak = float(np.max(np.abs(audio))) if audio.size else 0.0
        self.last_peak = peak
        self.last_rms = float(np.sqrt(np.mean(audio ** 2))) if audio.size else 0.0
        if peak > 1e-5:
            audio = (audio / peak * 0.9).astype(np.float32)
        return audio

    def reset(self) -> None:
        self._buf = np.zeros(0, dtype=np.float32)
        self._pre = []
        self._frames = []
        self._speaking = False
        self._silent = 0
        self._onset = 0
        self._hist.clear()
