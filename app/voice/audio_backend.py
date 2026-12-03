"""录音后端：优先 sounddevice（PortAudio），失败时回退 soundcard。

为什么要这层：soundcard 在 Windows 上要求设备的混音格式是
WAVE_FORMAT_EXTENSIBLE + IEEE float，遇到不满足的设备直接抛一个裸的
`AssertionError`——在本机上就是「麦克风完全打不开」，用户看到的就是
「我说的话没有反应」。PortAudio 不挑格式，所以拿它当主力。
"""
from __future__ import annotations

import numpy as np

TARGET_RATE = 16000

_CACHE: dict[str, object] = {}


def _sd():
    """延迟导入 sounddevice（打包体积和启动速度都友好一点）。"""
    mod = _CACHE.get("sd")
    if mod is None:
        import sounddevice as sd      # noqa: PLC0415
        mod = sd
        _CACHE["sd"] = mod
    return mod


def have_sounddevice() -> bool:
    try:
        _sd()
        return True
    except Exception:  # noqa: BLE001
        return False


# ----------------------------------------------------------------------
def resample(x: np.ndarray, src: int, dst: int = TARGET_RATE) -> np.ndarray:
    """线性重采样到 16k。整数倍时走均值抽取（更快），否则插值。"""
    x = np.asarray(x, dtype=np.float32).reshape(-1)
    if src == dst or x.size == 0:
        return x
    factor = src / dst
    if abs(factor - round(factor)) < 1e-6:
        k = int(round(factor))
        if k <= 1:
            return x
        pad = (-x.size) % k
        if pad:
            x = np.concatenate([x, np.zeros(pad, dtype=np.float32)])
        return x.reshape(-1, k).mean(axis=1).astype(np.float32)
    n = max(1, int(round(x.size * dst / src)))
    src_t = np.arange(x.size, dtype=np.float32) / float(src)
    dst_t = np.arange(n, dtype=np.float32) / float(dst)
    return np.interp(dst_t, src_t, x).astype(np.float32)


def downmix(data: np.ndarray) -> np.ndarray:
    arr = np.asarray(data, dtype=np.float32)
    if arr.ndim == 2:
        return arr.mean(axis=1).astype(np.float32)
    return arr.reshape(-1)


def rms(x: np.ndarray) -> float:
    x = np.asarray(x, dtype=np.float32).reshape(-1)
    return float(np.sqrt(np.mean(x ** 2))) if x.size else 0.0


# ----------------------------------------------------------------------
class DeviceInfo:
    __slots__ = ("id", "name", "backend", "samplerate", "channels")

    def __init__(self, id: str, name: str, backend: str, samplerate: int,
                 channels: int) -> None:
        self.id = id
        self.name = name
        self.backend = backend
        self.samplerate = samplerate
        self.channels = channels

    def __repr__(self) -> str:
        return f"<{self.backend} {self.name!r} {self.samplerate}Hz ch{self.channels}>"


def _sd_inputs() -> list[DeviceInfo]:
    """sounddevice 的输入设备列表（优先 WASAPI，去重）。"""
    sd = _sd()
    out: list[DeviceInfo] = []
    seen: set[str] = set()
    try:
        hostapis = sd.query_hostapis()
        devices = sd.query_devices()
    except Exception:  # noqa: BLE001
        return out
    wasapi = next((i for i, h in enumerate(hostapis) if "WASAPI" in h["name"]), None)
    order = [wasapi] if wasapi is not None else []
    order += [i for i in range(len(hostapis)) if i != wasapi]
    for api in order:
        if api is None:
            continue
        for idx, d in enumerate(devices):
            if d["hostapi"] != api or d["max_input_channels"] < 1:
                continue
            name = str(d["name"])
            if name in seen:
                continue
            seen.add(name)
            out.append(DeviceInfo(str(idx), name, "sounddevice",
                                  int(d["default_samplerate"] or 48000),
                                  int(d["max_input_channels"])))
        if out:
            break        # 只要优先级最高的那个 API
    return out


def _sc_inputs() -> list[DeviceInfo]:
    try:
        import soundcard as sc          # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return []
    out: list[DeviceInfo] = []
    try:
        for m in sc.all_microphones(include_loopback=False):
            out.append(DeviceInfo(str(m.name), str(m.name), "soundcard", 48000, 1))
    except Exception:  # noqa: BLE001
        return []
    return out


def list_input_devices() -> list[DeviceInfo]:
    devices = _sd_inputs()
    if not devices:
        devices = _sc_inputs()
    return devices


def list_input_names() -> list[str]:
    return [d.name for d in list_input_devices()]


def _match(devices: list[DeviceInfo], name: str | None) -> DeviceInfo | None:
    if not devices:
        return None
    if name:
        for d in devices:
            if d.name == name:
                return d
        for d in devices:
            if name in d.name or d.name in name:
                return d
    # 默认：sounddevice 的默认输入；否则第一个
    try:
        sd = _sd()
        idx = sd.default.device[0]
        for d in devices:
            if d.backend == "sounddevice" and d.id == str(idx):
                return d
    except Exception:  # noqa: BLE001
        pass
    return devices[0]


# ----------------------------------------------------------------------
class Recorder:
    """统一的录音入口：`with Recorder(name) as rec: rec.read_block()`。

    read_block() 返回 **16 kHz 单声道 float32**，长度约 seconds 秒。
    """

    def __init__(self, device_name: str | None = None, seconds: float = 0.1,
                 prefer_backend: str | None = None) -> None:
        self.device_name = device_name
        self.seconds = max(0.02, float(seconds))
        self.prefer_backend = prefer_backend
        self.device: DeviceInfo | None = None
        self.backend = ""
        self.samplerate = TARGET_RATE
        self.error = ""
        self._stream = None
        self._rec = None
        self._stack = None

    # ------------------------------------------------------------------
    def open(self) -> "Recorder":
        devices = list_input_devices()
        if self.prefer_backend:
            devices = [d for d in devices if d.backend == self.prefer_backend] or devices
        chosen = _match(devices, self.device_name)
        errors: list[str] = []
        if chosen is not None and chosen.backend == "sounddevice":
            try:
                self._open_sounddevice(chosen)
                return self
            except Exception as exc:  # noqa: BLE001
                errors.append(f"sounddevice: {type(exc).__name__}: {exc}")
        # 回退 soundcard
        for candidate in ([chosen] if chosen else []) + [
                d for d in devices if d.backend == "soundcard"]:
            if candidate is None or candidate.backend != "soundcard":
                continue
            try:
                self._open_soundcard(candidate)
                return self
            except Exception as exc:  # noqa: BLE001
                errors.append(f"soundcard({candidate.name}): {type(exc).__name__}: {exc}")
        # 两边都不行，再把 sounddevice 的其它设备都试一遍
        for candidate in devices:
            if candidate.backend != "sounddevice" or candidate is chosen:
                continue
            try:
                self._open_sounddevice(candidate)
                return self
            except Exception as exc:  # noqa: BLE001
                errors.append(f"sounddevice({candidate.name}): {type(exc).__name__}: {exc}")
        self.error = "；".join(errors)[:300] or "没有可用的录音设备"
        raise RuntimeError(self.error)

    # ------------------------------------------------------------------
    def _open_sounddevice(self, dev: DeviceInfo) -> None:
        sd = _sd()
        idx = int(dev.id)
        last = ""
        for rate in (dev.samplerate, 48000, 44100, 32000, 16000):
            for ch in (1, 2):
                if ch > max(1, dev.channels):
                    continue
                try:
                    stream = sd.InputStream(
                        samplerate=rate, channels=ch, dtype="float32", device=idx,
                        blocksize=max(128, int(rate * 0.05)), latency="high")
                    stream.start()
                    # 试读一块，确认真的能拿到数据
                    data, _overflowed = stream.read(max(1, int(rate * 0.02)))
                    if data is None or np.asarray(data).size == 0:
                        raise RuntimeError("没有读到数据")
                    self._stream = stream
                    self.device = dev
                    self.backend = "sounddevice"
                    self.samplerate = rate
                    self._channels = ch
                    return
                except Exception as exc:  # noqa: BLE001
                    last = f"{type(exc).__name__}: {exc}"
                    try:
                        stream.stop()
                        stream.close()
                    except Exception:  # noqa: BLE001
                        pass
        raise RuntimeError(last or "打不开")

    def _open_soundcard(self, dev: DeviceInfo) -> None:
        import soundcard as sc          # noqa: PLC0415
        mic = sc.get_microphone(id=str(dev.id), include_loopback=False)
        last = ""
        for rate in (48000, 44100, 32000, 16000):
            try:
                rec = mic.recorder(samplerate=rate, channels=1)
                rec.__enter__()
                self._rec = rec
                self._stack = mic
                self.device = dev
                self.backend = "soundcard"
                self.samplerate = rate
                self._channels = 1
                return
            except Exception as exc:  # noqa: BLE001
                last = f"{type(exc).__name__}: {exc}"
        raise RuntimeError(last or "打不开")

    # ------------------------------------------------------------------
    def read_block(self, seconds: float | None = None) -> np.ndarray:
        secs = self.seconds if seconds is None else max(0.02, float(seconds))
        n = max(64, int(self.samplerate * secs))
        if self.backend == "sounddevice":
            data, _overflowed = self._stream.read(n)
            mono = downmix(data)
        elif self.backend == "soundcard":
            data = self._rec.record(numframes=n)
            mono = downmix(data)
        else:
            raise RuntimeError("录音没有打开")
        return resample(mono, self.samplerate, TARGET_RATE)

    def skip(self, seconds: float) -> None:
        """暂停期间把数据读掉，避免积压。"""
        try:
            self.read_block(seconds)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    def close(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:  # noqa: BLE001
                pass
            self._stream = None
        if self._rec is not None:
            try:
                self._rec.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            self._rec = None

    def __enter__(self) -> "Recorder":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    # 便捷属性
    @property
    def name(self) -> str:
        return self.device.name if self.device else ""


# ----------------------------------------------------------------------
def probe(device_name: str | None = None, seconds: float = 1.2,
          block: float = 0.1) -> dict:
    """录一小段并返回电平统计，给「麦克风诊断」用。"""
    out = {"ok": False, "device": "", "backend": "", "samplerate": 0,
           "peak": 0.0, "rms": 0.0, "blocks": [], "error": "", "silent": True}
    rec = Recorder(device_name, seconds=block)
    try:
        rec.open()
        out.update(device=rec.name, backend=rec.backend, samplerate=rec.samplerate)
        peaks: list[float] = []
        levels: list[float] = []
        t = 0.0
        while t < seconds:
            chunk = rec.read_block(block)
            levels.append(rms(chunk))
            peaks.append(float(np.max(np.abs(chunk))) if chunk.size else 0.0)
            t += block
        out["blocks"] = levels
        out["rms"] = max(levels) if levels else 0.0
        out["peak"] = max(peaks) if peaks else 0.0
        out["silent"] = out["peak"] < 0.002
        out["ok"] = True
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        rec.close()
    return out
