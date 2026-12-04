"""faster-whisper 语音识别封装。

* 有 NVIDIA 显卡时自动走 CUDA（fp16），没有就退回 CPU（int8）；
* 用「瓦罗兰特词表」做 initial_prompt，显著减少 B点/绕后/下包 这类黑话被听错；
* 模型已下载时 local_files_only=True，启动不再联网校验，加载快很多。
"""
from __future__ import annotations

import ctypes
import os
import re
import sys
import threading
import time
from pathlib import Path

import numpy as np

from ..config import Config, project_root

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

HALLUCINATIONS = {
    "thank you", "thanks", "thank you very much", "thanks for watching",
    "please subscribe", "subscribe", "bye", "you", "mm", "uh", "oh",
    "the end", "subtitles by", "amara org", "www amara org",
    "请不吝点赞 订阅 转发 打赏支持明镜与点点栏目",
    "ご視聴ありがとうございました", "ありがとうございました",
}
PUNCT_RE = re.compile(r"[^\w\u3040-\u30ff\u3400-\u9fff]+")

# 配置里点的模型本机没装时，按这个顺序退到已经下载好的
FALLBACK_ORDER = ("small", "base", "tiny", "medium", "large-v3-turbo", "large-v3")


def _compression_ratio(text: str) -> float:
    """幻觉检测：Whisper 编话时输出大量重复字符，压缩比会异常高。"""
    import zlib
    raw = text.encode("utf-8", "ignore")
    if not raw:
        return 0.0
    return len(zlib.compress(raw, 6)) / max(1, len(raw))


def _looks_hallucinated(text: str) -> bool:
    """Whisper 幻觉的典型特征：大量重复字/词。

    不用压缩比判断（短文本 zlib 比例天然高，会误伤正常句子）。
    只看重复特征，这个很稳定。
    """
    if not text or len(text) < 2:
        return True
    # 0) 中文字幕/影视片头片尾的经典幻觉（Whisper 中文训练集的“口头禅”）
    lowered = text.replace(" ", "").lower()
    for phrase in HALLUCINATION_PHRASES:
        if phrase.lower() in lowered:
            return True
    # 1) 单字重复超过 6 次（如「啊啊啊啊啊啊」「ああああああ」）
    for ch in text:
        if ch.strip() and text.count(ch) >= 6:
            return True
    # 2) 同一个词组重复（如「许可しない、许可しない、许さなし」）
    words = PUNCT_RE.sub(" ", text).split()
    if words:
        for w in words:
            if len(w) >= 3 and words.count(w) >= 2:
                return True
    # 3) 相邻词完全相同超过 2 次（如「push b site push b site push b site」）
    if len(words) >= 4:
        repeats = sum(1 for i in range(1, len(words)) if words[i] == words[i-1])
        if repeats >= 2:
            return True
    return False


# Whisper 在“非人声”音频上最常编出来的句子（大多来自中文影视字幕训练语料）。
# 实测：一段麦克风撞击声被识别成「字幕志愿者 杨茜茜」。
HALLUCINATION_PHRASES = (
    "字幕提供", "字幕志愿者", "字幕组", "中文字幕", "翻译:", "校对:",
    "杨茜茜", "明镜与点点", "请不吝点赞", "点赞订阅", "订阅频道",
    "转发打赏", "感谢观看", "感谢收看", "下期再见", "谢谢观看",
)


# ----------------------------------------------------------------------
# 非人声检测：撞击、键盘、低频噪音不应该送去识别
def zero_crossing_rate(audio: np.ndarray) -> float:
    """过零率。人声一般 0.02~0.15；撞击/低频砰砰声 < 0.012。"""
    x = np.asarray(audio, dtype=np.float32).reshape(-1)
    if x.size < 2:
        return 0.0
    return float(np.mean(np.abs(np.diff(np.sign(x))) > 0))


def speech_like(audio: np.ndarray) -> tuple[bool, str]:
    """粗判这段音频是不是人声，返回 (是否像人声, 原因)。

    过零率 + 频谱能量分布双重判断：
    - 过零率太低 = 撞击/低频噪音
    - 频谱集中在极低频（<200Hz）= 机械振动/风噪
    - 频谱完全平坦 = 白噪声/数字噪声
    """
    x = np.asarray(audio, dtype=np.float32).reshape(-1)
    if x.size < 1600:                       # < 0.1s
        return False, "太短"
    duration = x.size / 16000
    zcr = zero_crossing_rate(x)
    if zcr < 0.012:
        return False, f"不是人声（过零率 {zcr:.3f}，像撞击/低频噪音）"

    # 频谱能量分布（用 0.5 秒窗口取平均）
    frame = min(x.size, 8000)
    spec = np.abs(np.fft.rfft(x[:frame] * np.hanning(frame)))
    freqs = np.fft.rfftfreq(frame, 1 / 16000)
    total = spec.sum() + 1e-9
    low = spec[freqs < 200].sum() / total
    mid = spec[(freqs >= 200) & (freqs < 2000)].sum() / total
    high = spec[freqs >= 2000].sum() / total

    if low > 0.85:
        return False, f"不是人声（{low*100:.0f}% 能量在 200Hz 以下，像机械/风噪）"
    if mid < 0.15 and high < 0.10:
        return False, "不像人声（频谱能量分布异常）"
    return True, ""


# 各语言的「游戏词表」提示，用来给解码器打底
PROMPTS = {
    "zh": ("以下是简体中文普通话的瓦罗兰特游戏语音：A点、B点、C点、中路、绕后、"
           "进攻、下包、拆包、残血、闪光弹、烟雾弹、保枪、经济局、快攻、回防。"
           "英雄：捷风、贤者、尚勃勒、钱包、奶妈、雷兹、火男、夜露、零、苏瓦。"),
    "en": ("VALORANT voice chat: push A site, B site, mid, rotate, flank, plant the spike, "
           "defuse, eco round, one HP, nice shot, hold the angle, fall back."),
    "ja": ("VALORANTのボイスチャット：Aサイト、Bサイト、ミッド、ローテート、"
           "フランク、突っ込む、スパイク設置、解除、エコ、残り1。"),
}


def _clean(text: str) -> str:
    text = text.strip()
    text = re.sub(r"\s+", " ", text)
    return text.strip(" ,.，。")


def normalize_audio(audio: np.ndarray, target_rms: float = 0.10,
                    peak_limit: float = 0.95) -> np.ndarray:
    """粗粒度 AGC：把一段语音的 RMS 拉到目标值，同时不削顶。

    麦克风音量千差万别（有的峰值 0.8，有的只有 0.005）。Whisper 对
    音量不是完全免疫，尤其短句；统一电平能明显提升「听不清」的情况。
    """
    x = np.asarray(audio, dtype=np.float32).reshape(-1)
    if x.size == 0:
        return x
    peak = float(np.max(np.abs(x)))
    if peak < 1e-6:
        return x
    rms = float(np.sqrt(np.mean(x ** 2)))
    gain = target_rms / max(rms, 1e-6)
    gain = min(gain, peak_limit / peak)      # 不削顶
    gain = max(0.05, min(60.0, gain))
    return (x * gain).astype(np.float32)


_CUDA_PRELOADED: list[str] = []


def _cuda_dirs() -> list[Path]:
    """可能放 cuBLAS/cuDNN 的目录（按优先级）。"""
    roots = [Path(sys.prefix) / "Lib" / "site-packages"]
    try:
        from ..config import project_root
        roots.append(project_root() / "cuda")        # 按需下载的显卡加速包
    except Exception:  # noqa: BLE001
        pass
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).parent
        roots += [base / "_internal", base]
    out: list[Path] = []
    for root in roots:
        for sub in ("nvidia/cublas/bin", "nvidia/cudnn/bin", "nvidia/cuda_nvrtc/bin"):
            p = root / sub
            if p.is_dir() and p not in out:
                out.append(p)
    return out


def _setup_cuda_dlls() -> list[str]:
    r"""把自带的 cuBLAS / cuDNN 绑给当前进程。

    只加 `os.add_dll_directory` 是不够的：如果系统 PATH 里已经有一份版本
    不匹配的 cuBLAS/cuDNN（很多机器装过 CUDA Toolkit 或别的 AI 软件），
    ctranslate2 会先绑定那一份，然后卡死在编码器前向里（实测卡死 >180s，
    GPU 利用率只有 15%，CPU 几乎不动）。
    所以这里用绝对路径**显式 LoadLibrary** 一遍，把正确版本先占住。
    """
    global _CUDA_PRELOADED
    loaded: list[str] = []
    for d in _cuda_dirs():
        try:
            os.add_dll_directory(str(d))
        except (OSError, AttributeError):
            pass
        # 显式加载，顺序：底层依赖在前
        for name in ("cublasLt64_12.dll", "cublas64_12.dll",
                     "cudnn_ops64_9.dll", "cudnn_graph64_9.dll",
                     "cudnn_engines_precompiled64_9.dll",
                     "cudnn_engines_runtime_compiled64_9.dll",
                     "cudnn_heuristic64_9.dll", "cudnn_adv64_9.dll",
                     "cudnn_cnn64_9.dll", "cudnn64_9.dll"):
            p = d / name
            if not p.is_file():
                continue
            try:
                ctypes.WinDLL(str(p))
                loaded.append(str(p))
            except OSError:
                pass
        os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")
    _CUDA_PRELOADED = loaded
    return loaded


def _log_boot(msg: str) -> None:
    """语音启动日志：出问题时能直接看出用了哪套 CUDA 库、有没有降级。"""
    try:
        import time as _t
        from ..config import project_root as _root
        path = _root() / "logs" / "asr_boot.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{_t.strftime('%H:%M:%S')} {msg}\n")
    except Exception:  # noqa: BLE001
        pass


class Asr:
    def __init__(self, cfg: Config, on_status=None):
        self.cfg = cfg
        self.on_status = on_status or (lambda *_: None)
        self.model = None
        self.ready = False
        self.device_used = ""
        self.compute_used = ""
        self.loading = False
        self.error = ""
        custom_dir = str(getattr(cfg, "asr_model_dir", "") or "").strip()
        self.model_dir = Path(custom_dir) if custom_dir else project_root() / "models"
        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._last_lang = ""
        self.last_reject = ""            # 上一次被丢掉的原因（给 UI 显示）

    # ------------------------------------------------------------------
    def _installed(self, name: str) -> Path | None:
        """本机已下载、文件完整的模型快照。

        只有 refs/ 或 trees/ 的半截目录（下载中断 / 只拉到元数据）不算数，
        否则界面会显示「已拥有」，实际一加载就报错。
        """
        try:
            if not self.model_dir.exists():
                return None
            for d in sorted(self.model_dir.glob("models--*")):
                if not d.name.lower().endswith("-" + name.lower()):
                    continue
                snaps = d / "snapshots"
                if not snaps.is_dir():
                    continue
                for sub in sorted(snaps.iterdir(), reverse=True):
                    if (sub / "model.bin").is_file() and (sub / "config.json").is_file():
                        return sub
        except OSError:
            pass
        return None

    def _pick_local_model(self) -> Path | None:
        """挑一个本机能直接用的模型：导入目录 > 配置的 > 已下载的别的。

        绝不在启动时偷偷联网下几百 MB～几 GB：下载一律走「模型 → 下载」，
        那里有队列、进度条和速度。
        """
        custom = (getattr(self.cfg, "asr_model_path", "") or "").strip()
        if custom:
            p = Path(custom)
            if (p / "model.bin").is_file() and (p / "config.json").is_file():
                return p
        wanted = str(getattr(self.cfg, "asr_model", "small") or "small")
        found = self._installed(wanted)
        if found is not None:
            return found
        for name in FALLBACK_ORDER:
            if name == wanted:
                continue
            found = self._installed(name)
            if found is not None:
                self.cfg.asr_model = name
                self.on_status("loading", f"{wanted} 还没下载，先用本机已有的 {name}")
                return found
        return None

    def ensure_loaded(self, timeout: float = 600.0) -> bool:
        if self.model is not None:
            return True
        with self._lock:
            if self.model is not None:
                return True
            self.loading = True
            self.on_status("loading", "正在加载语音模型…")

            target = self._pick_local_model()
            if target is None:
                self.loading = False
                self.error = "语音模型还没下载"
                self.on_status("missing",
                               "语音模型还没下载：到「模型 → 语音包」下载一个（有进度条）")
                return False

            from faster_whisper import WhisperModel

            dev_cfg = str(getattr(self.cfg, "asr_device", "auto") or "auto").lower()
            comp_cfg = str(getattr(self.cfg, "asr_compute", "auto") or "auto").lower()
            plan: list[tuple[str, str]] = []
            if dev_cfg in ("auto", "cuda"):
                plan.append(("cuda", "float16" if comp_cfg == "auto" else comp_cfg))
            if dev_cfg in ("auto", "cpu") or not plan:
                plan.append(("cpu", "int8" if comp_cfg == "auto" else comp_cfg))

            self.model_dir.mkdir(parents=True, exist_ok=True)
            last_err = ""
            for device, compute in plan:
                if device == "cuda":
                    loaded = _setup_cuda_dlls()
                    _log_boot(f"cuda dlls preloaded: {len(loaded)} 个 · "
                              + (os.path.dirname(loaded[0]) if loaded else "未找到自带库"))
                try:
                    model = WhisperModel(str(target), device=device,
                                         compute_type=compute, local_files_only=True)
                except Exception as exc:  # noqa: BLE001
                    last_err = f"{device}: {type(exc).__name__}: {exc}"
                    _log_boot(f"{device} 加载失败：{last_err[:120]}")
                    continue

                if device == "cuda":
                    # 卡死兜底：某些机器上 CUDA 能加载但第一次前向会挂住
                    # （系统里有版本不匹配的 cuBLAS/cuDNN）。用带超时的预热探测，
                    # 超时就换 CPU，绝不让整个程序卡在识别上。
                    ok, cost = self._probe(model, timeout=20.0)
                    _log_boot(f"cuda probe ok={ok} cost={cost:.1f}s")
                    if not ok:
                        last_err = "cuda 预热超时（显卡加速不可用，已改用 CPU）"
                        try:
                            del model
                        except Exception:  # noqa: BLE001
                            pass
                        continue
                self.model = model
                self.device_used, self.compute_used = device, compute
                break

            self.loading = False
            if self.model is None:
                self.error = last_err or "未知错误"
                self.on_status("error", f"语音模型加载失败：{self.error}")
                return False
            tag = "GPU" if self.device_used == "cuda" else "CPU"
            if self.device_used == "cuda":
                try:
                    probe = np.zeros(16000, dtype=np.float32)
                    list(self.model.transcribe(probe, language="zh", beam_size=1)[0])
                except Exception:  # noqa: BLE001
                    pass
            self.ready = True
            _log_boot(f"ready device={self.device_used} compute={self.compute_used}")
            self.on_status("ready", f"语音模型就绪（{tag} · {self.cfg.asr_model}）")
            return True

    # ------------------------------------------------------------------
    @staticmethod
    def _probe(model, timeout: float = 20.0) -> tuple[bool, float]:
        """带超时的预热探测：跑一段静音，确认前向真的能返回。"""
        done = threading.Event()
        result = {"ok": False}
        t0 = time.time()

        def run() -> None:
            try:
                probe = np.zeros(16000, dtype=np.float32)
                list(model.transcribe(probe, language="zh", beam_size=1)[0])
                result["ok"] = True
            except Exception:  # noqa: BLE001
                result["ok"] = False
            finally:
                done.set()

        threading.Thread(target=run, daemon=True, name="cuda-probe").start()
        finished = done.wait(timeout)
        return bool(finished and result["ok"]), time.time() - t0

    # ------------------------------------------------------------------
    def _prompt_for(self, language: str | None) -> str | None:
        if language:
            return PROMPTS.get(language)
        return PROMPTS.get(self._last_lang) if self._last_lang else None

    def transcribe(self, audio: np.ndarray, language: str | None = None,
                   strict: bool = True) -> dict | None:
        """识别一段语音。

        strict=True  ：给队友语音用（宁可漏，不要瞎编）
        strict=False ：给「我说的话」用（宁可多认，也不要一直「听不清」）

        丢弃时会把原因写进 self.last_reject，UI 可以直接告诉用户为什么。
        """
        if not self.ensure_loaded():
            self.last_reject = "语音模型未就绪"
            return None
        raw = np.asarray(audio, dtype=np.float32).reshape(-1)
        # 先判是不是人声：撞击声/键盘声/低频噪音直接丢掉，
        # 否则 Whisper 会把它“翻译”成字幕组成员名单（实测「字幕志愿者 杨茜茜」）
        ok, reason = speech_like(raw)
        if not ok:
            self.last_reject = reason
            return None
        audio = normalize_audio(raw)
        allow = {str(x).lower() for x in self.cfg.asr_languages}
        prompt = self._prompt_for(language)
        try:
            # ctranslate2 的 CUDA 模型不能并发推理（会直接把上下文搞崩），这里串行化
            with self._infer_lock:
                segments, info = self.model.transcribe(
                    audio,
                    language=language,
                    initial_prompt=prompt,
                    beam_size=1 if strict else 3,
                    vad_filter=False,          # 前面已经有自己的 VAD 切段了，再做一次纯属浪费
                    without_timestamps=True,   # 不要时间戳，解码更快
                    condition_on_previous_text=False,
                    no_speech_threshold=0.55 if strict else 0.9,
                    log_prob_threshold=-1.0 if strict else -2.0,
                    temperature=0.0,
                )
                segs = list(segments)
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"
            self.last_reject = f"识别异常：{exc}"
            return None
        if not segs:
            self.last_reject = "没有识别出内容"
            return None

        lang = (info.language or "").lower()
        text = _clean(" ".join(s.text for s in segs))
        if not text:
            self.last_reject = "识别结果为空"
            return None
        avg_logprob = sum(s.avg_logprob for s in segs) / len(segs)
        no_speech = max(s.no_speech_prob for s in segs)
        compact = PUNCT_RE.sub(" ", text.lower()).strip()
        if compact in HALLUCINATIONS or any(h in compact for h in HALLUCINATIONS if len(h) > 4):
            self.last_reject = f"疑似幻听「{text[:12]}」"
            return None
        # 幻觉过滤：复读机式输出、字幕组口头禅
        if _looks_hallucinated(text):
            self.last_reject = f"疑似幻觉「{text[:12]}」"
            return None
        if strict:
            if no_speech > 0.55 and avg_logprob < -0.75:
                self.last_reject = f"置信度低（no_speech={no_speech:.2f}）"
                return None
            if avg_logprob < -1.1:
                self.last_reject = f"置信度低（logprob={avg_logprob:.2f}）"
                return None
        if len(PUNCT_RE.sub("", text)) < 2:
            self.last_reject = "内容太短"
            return None
        if allow and lang not in allow and info.language_probability > 0.55:
            self.last_reject = f"语言 {lang} 不在允许范围"
            return None
        # 记住这局队友说哪国话，下次用对应词表打底
        if lang and info.language_probability > 0.6:
            self._last_lang = lang
        self.last_reject = ""
        return {"text": text, "lang": lang, "prob": float(info.language_probability),
                "no_speech": float(no_speech), "logprob": float(avg_logprob)}
