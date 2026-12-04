"""「我说的话」：麦克风 -> 中文识别 -> 日文 / 英文译文。

和「队友语音」的区别：
* 采集的是麦克风（不是系统环回）；
* 识别出来的是中文，再反向翻成日文和英文，方便复制粘贴到游戏聊天框。

V1.1 修的两个坑：
1. 以前先判 `asr.ready` 再调 transcribe，而 ready 只有在 transcribe 内部才会
   变 True —— 于是永远不加载、永远没反应（死锁）。现在启动就后台预热模型。
2. translator 以前是构造时抓的一个实例；用户改了「引擎」之后 App 会重建
   Translator，这里还拿着旧的，所以配了大模型也不走。现在每次都用 getter 取。
"""
from __future__ import annotations

import queue
import threading
import time

import numpy as np

from ..config import Config, project_root
from .mic import MicCapture
from .vad import Segmenter


class SelfTalk:
    def __init__(self, cfg: Config, translator, on_result=None, on_status=None,
                 asr=None):
        self.cfg = cfg
        self._translator = translator          # 实例或「返回实例」的可调用对象
        self.on_result = on_result or (lambda *_: None)
        self.on_status = on_status or (lambda *_: None)
        self.asr = asr
        self.stop = threading.Event()
        self._raw: queue.Queue = queue.Queue(maxsize=200)
        self._segs: queue.Queue = queue.Queue(maxsize=16)
        self.capture: MicCapture | None = None
        self.segmenter = Segmenter(
            # 「我说的话」是一整句中文，要比队友语音更耐心：
            # 停顿 700ms 才算说完（避免一句话被切成几段只认出半截），
            # 最少 380ms 才算一句话（过滤咳嗽/敲键盘）
            threshold=max(0.0035, float(cfg.vad_threshold) * 0.6),
            silence_ms=700,
            min_ms=380,
            max_s=min(12.0, cfg.vad_max_s),
            preroll_ms=400,
        )
        self.status = "idle"
        self.note = ""
        self.last: dict = {}
        self.count = 0
        self.translated = 0
        self.last_text = ""
        self.last_peak = 0.0
        self._paused = threading.Event()
        self._last_good_status = ""      # 最近一次成功翻译的状态（不被噪音丢弃覆盖）

    # ------------------------------------------------------------------
    @property
    def translator(self):
        """每次都取最新的翻译器（用户改完引擎要立刻生效）。"""
        t = self._translator
        return t() if callable(t) else t

    def start(self) -> None:
        if self.capture is not None:
            return
        self.status = "starting"
        self.capture = MicCapture(self.cfg, self._raw, self.stop)
        self.capture.start()
        threading.Thread(target=self._segment_loop, daemon=True, name="self-vad").start()
        threading.Thread(target=self._work_loop, daemon=True, name="self-asr").start()
        threading.Thread(target=self._warm_asr, daemon=True, name="self-warm").start()
        self.on_status("running", "麦克风已启动，说中文试试")

    def stop_all(self) -> None:
        self.stop.set()
        if self.capture is not None:
            self.capture.pause(True)
        self.capture = None
        self.status = "idle"

    def pause(self, flag: bool) -> None:
        self._paused.set() if flag else self._paused.clear()

    # ------------------------------------------------------------------
    def _warm_asr(self) -> None:
        """启动就把语音模型加载好，别等用户开口才去加载（会丢第一句）。"""
        asr = self.asr
        if asr is None:
            self.on_status("error", "缺少语音组件（安装语音.bat）")
            return
        if getattr(asr, "ready", False):
            self.on_status("ready", "语音模型已就绪，说中文试试")
            return
        self.on_status("loading", "正在加载语音模型（首次约 10~30 秒）…")
        try:
            ok = asr.ensure_loaded()
        except Exception as exc:  # noqa: BLE001
            self.on_status("error", f"语音模型加载失败：{exc}"[:90])
            return
        if ok:
            self.on_status("ready", "语音模型已就绪，说中文试试")
        else:
            self.on_status("error", f"语音模型加载失败：{asr.error}"[:90])

    def _segment_loop(self) -> None:
        while not self.stop.is_set():
            try:
                chunk = self._raw.get(timeout=0.2)
            except queue.Empty:
                continue
            if self._paused.is_set():
                continue
            for utt in self.segmenter.push(chunk):
                try:
                    self._segs.put_nowait(utt)
                except queue.Full:
                    pass

    def _work_loop(self) -> None:
        asr = self.asr
        while not self.stop.is_set():
            try:
                audio = self._segs.get(timeout=0.3)
            except queue.Empty:
                continue
            if self._paused.is_set() or asr is None:
                continue
            if not getattr(asr, "ready", False):
                self.on_status("loading", "语音模型还在加载，这句话先跳过…")
                if not asr.ensure_loaded():
                    self.on_status("error", f"语音模型加载失败：{asr.error}"[:90])
                continue

            lang = str(getattr(self.cfg, "selftalk_language", "zh") or "").lower()
            self.on_status("recognizing", "正在识别…")
            # strict=True：宁可回「没听清」，也不能编一句不是你说的话
            # （宽松模式下 Whisper 会把噪音/半截音频编成中文，实测编出过「字幕提供」）
            res = asr.transcribe(audio, language=None if lang in ("", "auto") else lang,
                                 strict=True)
            peak = float(np.max(np.abs(audio))) if audio.size else 0.0
            raw_peak = getattr(self.segmenter, "last_peak", 0.0)  # VAD 归一化前的真实峰值
            if not res:
                reason = getattr(asr, "last_reject", "") or "没听清"
                self._log_utt(audio, peak, "", reason, raw_peak)
                self._dump_utterance(audio, tag="reject")
                # 如果最近刚成功翻译过，不显示噪音丢弃的提示（避免覆盖好消息）
                if self._last_good_status and time.time() - self.last.get("ts", 0) < 8:
                    pass    # 保持上一次成功翻译的状态
                else:
                    self.on_status("ready", f"{reason}（原始电平 {raw_peak:.4f}）")
                continue
            text = (res.get("text") or "").strip()
            if len(text) < 2:
                continue
            self.last_peak = peak
            self._log_utt(audio, peak, text, "", raw_peak)
            self._dump_utterance(audio, tag="ok")
            src = res.get("lang") or "zh"
            if src not in ("zh", "en", "ja"):
                src = "zh"
            self.last_text = text
            self.on_status("translating", f"「{text}」→ 翻译中…")

            mode = str(getattr(self.cfg, "translate_speed_mode", "local_first") or "local_first")
            if mode == "local_first":
                self._translate_dual(text, src)
            else:
                ja, en, src_tag = self._translate_pair(text, src)
                self.count += 1
                self.translated += 1
                self.last = {"zh": text, "ja": ja, "en": en, "src": src,
                             "src_tag": src_tag, "ts": time.time()}
                self.on_result(dict(self.last))
                good_status = f"已翻译 {self.translated} 句 · {src_tag}"
                self._last_good_status = good_status
                self.on_status("ready", good_status)

    # ------------------------------------------------------------------
    def _translate_dual(self, text: str, src: str) -> None:
        """双轨翻译：机翻秒出 + 大模型升级。

        1. 先用机翻/缓存/术语出结果（~200ms），立刻显示
        2. 后台跑大模型翻译（~1-2s），好了就替换
        3. 用户永远看到东西，大模型好的时候自动升级
        """
        tr = self.translator
        if tr is None:
            return
        targets = [t for t in ("ja", "en") if t != src]
        if not targets:
            return

        # 第一步：秒出机翻
        fast_out: dict[str, str] = {}
        fast_provs: list[str] = []
        lock = threading.Lock()

        def fast_job(tgt: str) -> None:
            try:
                r = tr.translate_to_fast(text, src, tgt)
                val = (r.text if r else "") or ""
                prov = (r.provider if r else "") or ""
            except Exception:  # noqa: BLE001
                val, prov = "", ""
            with lock:
                fast_out[tgt] = val
                if prov:
                    fast_provs.append(prov)

        threads = [threading.Thread(target=fast_job, args=(t,), daemon=True,
                                    name=f"fast-{t}") for t in targets]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        with lock:
            snap = dict(fast_out)
            provs = list(fast_provs)

        ja, en = snap.get("ja", ""), snap.get("en", "")
        tag = self._source_tag(provs, self.cfg) if provs else ""

        # 机翻有结果就先显示
        if ja or en:
            self.count += 1
            self.translated += 1
            self.last = {"zh": text, "ja": ja, "en": en, "src": src,
                         "src_tag": tag or "🔄 免费机翻", "ts": time.time()}
            self.on_result(dict(self.last))
            status = f"已翻译 {self.translated} 句 · {tag or '🔄 免费机翻'}"
            self._last_good_status = status
            self.on_status("ready", status)

        # 第二步：后台跑大模型升级
        if tr.llm_provider is None:
            return    # 没配大模型，机翻就是最终结果

        def upgrade_job() -> None:
            try:
                ja2, en2, tag2 = self._translate_pair(text, src)
            except Exception:  # noqa: BLE001
                return
            # 大模型结果和机翻一样就不用替换
            if ja2 == ja and en2 == en:
                return
            if not ja2 and not en2:
                return
            self.translated += 1
            self.last = {"zh": text, "ja": ja2 or ja, "en": en2 or en, "src": src,
                         "src_tag": tag2, "ts": time.time()}
            self.on_result(dict(self.last))
            status = f"已翻译 {self.translated} 句 · {tag2} ↑已升级"
            self._last_good_status = status
            self.on_status("ready", status)

        threading.Thread(target=upgrade_job, daemon=True, name="llm-upgrade").start()

    # ------------------------------------------------------------------
    def _translate_pair(self, text: str, src: str) -> tuple[str, str, str]:
        """日/英一起翻译：两个目标并行，省一半等待时间。

        返回 (日语, 英语, 来源标记)，来源标记告诉 UI 这次是
        走了在线大模型还是免费机翻。
        """
        tr = self.translator
        if tr is None:
            return "", "", ""
        targets = [t for t in ("ja", "en") if t != src]
        out: dict[str, str] = {}
        providers: list[str] = []
        lock = threading.Lock()

        def job(tgt: str) -> None:
            try:
                r = tr.translate_to(text, src, tgt)
                value = (r.text if r else "") or ""
                prov = (r.provider if r else "") or ""
            except Exception:  # noqa: BLE001
                value, prov = "", ""
            with lock:
                out[tgt] = value
                if prov:
                    providers.append(prov)

        threads = [threading.Thread(target=job, args=(t,), daemon=True,
                                    name=f"self-{t}") for t in targets]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)
        with lock:
            snapshot = dict(out)
            provs = list(providers)
        tag = self._source_tag(provs, self.cfg)
        return snapshot.get("ja", ""), snapshot.get("en", ""), tag

    @staticmethod
    def _source_tag(providers: list[str], cfg=None) -> str:
        """把 provider 名字翻译成人能看懂的来源标记。

        provider 可能是 llm / youdao / bing / 术语 / 缓存(原始来源) 等。
        """
        if not providers:
            return ""
        names = set(providers)
        # LLM
        if names & {"llm", "openai"}:
            try:
                from .. import llm as llm_mod
                if cfg is None:
                    from ..config import Config
                    cfg = Config()
                s = llm_mod.effective(cfg)
                label = s.label.split("（")[0].strip()
                return f"🤖 {label}"
            except Exception:  # noqa: BLE001
                return "🤖 在线大模型"
        # 缓存命中：带上原始来源
        for p in providers:
            if p.startswith("缓存"):
                orig = ""
                if "(" in p:
                    orig = p.split("(", 1)[1].rstrip(")")
                if orig in ("llm", "openai"):
                    try:
                        from .. import llm as llm_mod
                        if cfg is None:
                            from ..config import Config
                            cfg = Config()
                        s = llm_mod.effective(cfg)
                        return f"⚡ 缓存 · {s.label.split('（')[0].strip()}"
                    except Exception:  # noqa: BLE001
                        return "⚡ 缓存 · 在线大模型"
                if orig:
                    return f"⚡ 缓存 · {orig}"
                return "⚡ 缓存"
        if "术语" in names:
            return "📋 术语直译"
        return "🔄 免费机翻"

    # ------------------------------------------------------------------
    @staticmethod
    def _log_utt(audio, peak: float, text: str, reject: str,
                 raw_peak: float = 0.0) -> None:
        """每句话都记一行：多长、多响、过零率、认出了什么/为什么丢掉。

        排查「说了但不识别」时，这一行就能判断是没收到人声、太短、还是被过滤。
        """
        try:
            import numpy as _np
            x = _np.asarray(audio, dtype=_np.float32).reshape(-1)
            zcr = float(_np.mean(_np.abs(_np.diff(_np.sign(x))) > 0)) if x.size > 1 else 0.0
            path = project_root() / "logs" / "asr.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%H:%M:%S')} dur={x.size/16000:.2f}s "
                         f"raw={raw_peak:.4f} peak={peak:.4f} zcr={zcr:.3f} "
                         f"{'-> ' + text if text else '丢弃: ' + reject}\n")
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _dump_utterance(audio: np.ndarray, tag: str = "ok") -> None:
        """把每句识别用的音频存下来（成功和被丢弃的都存），方便事后分析质量。"""
        try:
            import wave
            path = project_root() / "logs" / f"last_utterance_{tag}.wav"
            path.parent.mkdir(parents=True, exist_ok=True)
            data = (np.clip(np.asarray(audio, dtype=np.float32), -1, 1) * 32767).astype(np.int16)
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16000)
                w.writeframes(data.tobytes())
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    @property
    def level(self) -> float:
        return self.capture.level if self.capture else 0.0

    @property
    def peak(self) -> float:
        return getattr(self.capture, "peak", 0.0) if self.capture else 0.0

    def live_text(self) -> str:
        """给 UI 每秒刷新的「实时状态」：设备、电平、队列。"""
        cap = self.capture
        if cap is None:
            return "麦克风未启动"
        if cap.status == "error":
            return f"麦克风出错：{cap.error[:60]}"
        if cap.status != "running":
            return "麦克风启动中…"
        level = cap.level
        bars = int(min(1.0, level / 0.05) * 12)
        meter = "█" * bars + "·" * (12 - bars)
        hint = "（没检测到声音，检查麦克风是否被静音）" if level < 0.002 else ""
        return f"{cap.describe()}  音量 [{meter}] {level:.4f}{hint}"
