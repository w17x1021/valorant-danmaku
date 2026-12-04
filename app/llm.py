"""大模型翻译引擎：在线 API（DeepSeek / OpenAI / 硅基流动 …）与本地模型（Ollama / LM Studio / llama.cpp）。

设计目标只有一个：**尽量快**。实时字幕等不起，所以：
* 走 OpenAI 兼容的 `/chat/completions`，所有厂商共用一个实现；
* 复用 TCP/TLS 连接（keep-alive），省掉每次 100~300ms 的握手；
* 提示词压到最短：一句系统提示 + 原句，输出上限按短句给（默认 200 token）；
* 只返回译文本身，不做解释，避免多吐几十个 token 拖慢。
"""
from __future__ import annotations

import gzip
import http.client
import json
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from .config import Config

UA = "valorant-danmaku/1.1 (+https://github.com/w17x1021/valorant-danmaku)"


class LLMError(RuntimeError):
    """调用大模型失败（带上人能看懂的原因）。"""


# ----------------------------------------------------------------------
# 预设：本地 3 个 + 国内在线 5 个 + 自定义
@dataclass(frozen=True)
class Preset:
    id: str
    label: str
    kind: str            # online / local
    base: str
    model: str
    needs_key: bool
    hint: str = ""
    extra: dict | None = None   # 额外请求体字段（例如关掉思考，见火山方舟）


PRESETS: list[Preset] = [
    # ===== 三大引擎（单独一栏，排最前）=====
    Preset("ark", "豆包 · 火山方舟（国内直连）", "online",
           "https://ark.cn-beijing.volces.com/api/v3", "deepseek-v4-1-flash-260910", True,
           "token 以 ark- 开头；模型要先在方舟控制台开通。已默认关掉思考（1.3s→0.7s）",
           {"thinking": {"type": "disabled"}}),
    Preset("deepseek", "DeepSeek（国内直连，便宜）", "online",
           "https://api.deepseek.com/v1", "deepseek-chat", True,
           "充 10 块能用很久；延迟约 0.5~1.2s"),
    Preset("xiaomi", "小米 MiMo（国内直连）", "online",
           "https://api.xiaomimimo.com/v1", "mimo-v2.6-flash", True,
           "小米大模型 API；密钥 sk- 开头。模型可用「拉取列表」选（mimo-v2.6-flash 最快）"),
    # ===== 其他在线模型 =====
    Preset("siliconflow", "硅基流动 SiliconFlow（有免费额度）", "online",
           "https://api.siliconflow.cn/v1", "Qwen/Qwen2.5-7B-Instruct", True,
           "国内直连，小模型够快"),
    Preset("zhipu", "智谱 GLM（glm-4-flash 免费）", "online",
           "https://open.bigmodel.cn/api/paas/v4", "glm-4-flash", True,
           "flash 模型免费，速度不错"),
    Preset("moonshot", "月之暗面 Kimi", "online",
           "https://api.moonshot.cn/v1", "moonshot-v1-8k", True,
           "长文本强，短句略慢"),
    Preset("qwen", "阿里通义千问（兼容模式）", "online",
           "https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-plus", True,
           "需要 DashScope key"),
    Preset("openai", "OpenAI（需要外网）", "online",
           "https://api.openai.com/v1", "gpt-4o-mini", True,
           "国内直连不通，得挂代理"),
    # ===== 本地模型 =====
    Preset("ollama", "本地 Ollama", "local",
           "http://127.0.0.1:11434/v1", "qwen2.5:7b", False,
           "先 `ollama serve`，再 `ollama pull qwen2.5:7b`"),
    Preset("lmstudio", "本地 LM Studio", "local",
           "http://127.0.0.1:1234/v1", "qwen2.5-7b-instruct", False,
           "LM Studio 里开启 Local Server"),
    Preset("llamacpp", "本地 llama.cpp server", "local",
           "http://127.0.0.1:8080/v1", "local-model", False,
           "llama-server -m model.gguf --port 8080"),
    Preset("custom", "自定义（任何 OpenAI 兼容接口）", "online",
           "", "", False, "填完整地址，例如 https://your-host/v1"),
]
PRESET_BY_ID = {p.id: p for p in PRESETS}
KIND_LABEL = {"online": "在线模型", "local": "本地模型"}

TARGET_NAMES = {"zh-Hans": "简体中文", "zh": "简体中文", "ja": "日语", "en": "英语"}

# 提示词尽量短：短 = token 少 = 快
SYSTEM_ZH = (
    "你是 VALORANT 游戏内聊天的翻译。把用户的话翻成简体中文，"
    "口语、简短，保留玩家叫法：A/B点、中路、绕后、下包、拆包、残血、经济局、保枪、快攻。"
    "只输出译文，不要解释、不要引号。"
)
SYSTEM_OUT = (
    "你是 VALORANT 游戏内聊天的翻译。把用户的中文翻成自然的{target}，"
    "像玩家在游戏里打字的短句；术语用 {target} 的玩家常用说法。"
    "只输出译文，不要解释、不要引号。"
)
SAMPLE = "nice shot, push b site"


def system_prompt(tgt: str, src: str | None = None) -> str:
    if str(tgt).startswith("zh"):
        return SYSTEM_ZH
    return SYSTEM_OUT.format(target=TARGET_NAMES.get(str(tgt), "英语"))


def fast_max_tokens() -> int:
    """翻译短句用的 token 上限：越小越快。一般译文 < 50 token。"""
    return 80


def normalize_base(base: str) -> str:
    """把用户随手填的地址补成可用的 base_url。"""
    base = (base or "").strip().rstrip("/")
    if not base:
        return ""
    if "://" not in base:
        base = "http://" + base
    return base


# ----------------------------------------------------------------------
@dataclass
class Settings:
    """配置解析结果（预设 + 用户覆盖）。"""

    enabled: bool
    preset: Preset
    base: str
    model: str
    key: str
    first: bool
    timeout: float
    temperature: float
    max_tokens: int
    extra: dict = field(default_factory=dict)

    @property
    def kind(self) -> str:
        return self.preset.kind

    @property
    def label(self) -> str:
        return self.preset.label

    def describe(self) -> str:
        if not self.enabled:
            return "未启用（用免费机翻）"
        tag = KIND_LABEL.get(self.kind, "在线模型")
        return f"{tag}：{self.model or '未填模型'} @ {self.base or '未填地址'}"


def effective(cfg: Config) -> Settings:
    preset = PRESET_BY_ID.get(str(getattr(cfg, "llm_preset", "deepseek"))) or PRESETS[0]
    base = normalize_base(getattr(cfg, "llm_base", "") or preset.base)
    model = (getattr(cfg, "llm_model", "") or preset.model or "").strip()
    return Settings(
        enabled=bool(getattr(cfg, "llm_enabled", False)),
        preset=preset,
        base=base,
        model=model,
        key=(getattr(cfg, "llm_key", "") or "").strip(),
        first=bool(getattr(cfg, "llm_first", True)),
        timeout=max(1.0, float(getattr(cfg, "llm_timeout", 8.0) or 8.0)),
        temperature=max(0.0, min(1.0, float(getattr(cfg, "llm_temperature", 0.1) or 0.0))),
        max_tokens=max(32, min(1024, int(getattr(cfg, "llm_max_tokens", 200) or 200))),
        extra=dict(preset.extra or {}),
    )


def save_preset(cfg: Config, preset_id: str) -> None:
    """切预设时把地址/模型名填成该预设的默认值（用户可以再改）。"""
    preset = PRESET_BY_ID.get(preset_id)
    if preset is None:
        return
    cfg.llm_preset = preset.id
    cfg.llm_base = preset.base
    cfg.llm_model = preset.model


def _friendly_error(status: int, body: str) -> str:
    text = body.strip()[:200]
    try:
        data = json.loads(body)
        err = data.get("error")
        if isinstance(err, dict):
            text = str(err.get("message") or err)[:200]
        elif err:
            text = str(err)[:200]
        elif data.get("message"):
            text = str(data["message"])[:200]
    except Exception:  # noqa: BLE001
        pass
    hints = {
        400: "请求被拒（常见：模型名写错）",
        401: "token 不对或没有权限",
        403: "这个 token 没有权限",
        404: "地址不对（要带 /v1）或模型不存在",
        429: "被限流了，等一会儿或换模型",
        500: "服务端出错",
        502: "网关错误",
        503: "服务不可用",
    }
    hint = hints.get(status, f"HTTP {status}")
    return f"{hint}：{text}"


class LLMClient:
    """OpenAI 兼容的 chat 客户端：连接池 + token 统计。

    为什么是「池」而不是一条连接：实时场景会同时有多个翻译（队友聊天多个
    说话人、我说的话要同时出日/英两句）。http.client 的连接不是线程安全的，
    两个线程共用一条会互相打断（表现是服务端 ConnectionAborted / 客户端
    偶尔空回复）。这里用信号量限流的空闲连接池：每条连接同一时刻只给一个
    线程，用完放回。
    """

    MAX_CONNS = 4

    def __init__(self, base: str, key: str = "", model: str = "",
                 timeout: float = 8.0, temperature: float = 0.1,
                 max_tokens: int = 200, extra: dict | None = None) -> None:
        self.base = normalize_base(base)
        self.key = key
        self.model = model
        self.timeout = timeout
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.extra = dict(extra or {})
        self._lock = threading.Lock()
        self._free: list[http.client.HTTPConnection] = []
        self._sem = threading.Semaphore(self.MAX_CONNS)
        self.usage = {"calls": 0, "prompt": 0, "completion": 0,
                      "last_error": ""}

    # ------------------------------------------------------------------
    def _parts(self) -> tuple[str, str, int, str]:
        parsed = urllib.parse.urlsplit(self.base)
        scheme = parsed.scheme or "http"
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if scheme == "https" else 80)
        prefix = parsed.path.rstrip("/")
        return scheme, host, port, prefix

    def _new_conn(self) -> http.client.HTTPConnection:
        scheme, host, port, _prefix = self._parts()
        cls = (http.client.HTTPSConnection if scheme == "https"
               else http.client.HTTPConnection)
        return cls(host, port, timeout=self.timeout)

    def _acquire(self) -> http.client.HTTPConnection:
        self._sem.acquire()
        with self._lock:
            if self._free:
                return self._free.pop()
        try:
            return self._new_conn()
        except Exception:
            self._sem.release()
            raise

    def _release(self, conn: http.client.HTTPConnection) -> None:
        with self._lock:
            if len(self._free) < self.MAX_CONNS:
                self._free.append(conn)
                self._sem.release()
                return
        self._hard_close(conn)
        self._sem.release()

    @staticmethod
    def _hard_close(conn: http.client.HTTPConnection) -> None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass

    def _drop(self) -> None:
        with self._lock:
            free, self._free = self._free, []
        for conn in free:
            self._hard_close(conn)

    def close(self) -> None:
        self._drop()

    def _headers(self) -> dict[str, str]:
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": UA,
            "Connection": "keep-alive",
        }
        if self.key:
            hdrs["Authorization"] = f"Bearer {self.key}"
        return hdrs

    # ------------------------------------------------------------------
    def chat(self, system: str, user: str, *, timeout: float | None = None,
             max_tokens: int | None = None, temperature: float | None = None) -> "Reply":
        if not self.base:
            raise LLMError("没填接口地址")
        if not self.model:
            raise LLMError("没填模型名")
        payload = {
            "model": self.model,
            "temperature": self.temperature if temperature is None else temperature,
            "max_tokens": self.max_tokens if max_tokens is None else max_tokens,
            "stream": False,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        if self.extra:
            payload.update(self.extra)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        path = self._path("/chat/completions")
        t0 = time.time()
        raw, status = self._post(path, body, timeout)
        try:
            data = self._decode(raw, status)
        except LLMError:
            # 有些模型不认 thinking 之类的额外字段（400）：去掉它们再试一次
            if not (self.extra and status == 400):
                raise
            for k in self.extra:
                payload.pop(k, None)
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            raw, status = self._post(path, body, timeout)
            data = self._decode(raw, status)
        latency = time.time() - t0
        try:
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            text = (msg.get("content") or choice.get("text") or "").strip()
        except Exception:  # noqa: BLE001
            text = ""
        if not text:
            raise LLMError("模型没有返回内容")
        usage = data.get("usage") or {}
        reply = Reply(text=text,
                      prompt_tokens=int(usage.get("prompt_tokens") or 0),
                      completion_tokens=int(usage.get("completion_tokens") or 0),
                      latency=latency,
                      model=str(data.get("model") or self.model))
        with self._lock:
            self.usage["calls"] += 1
            self.usage["prompt"] += reply.prompt_tokens
            self.usage["completion"] += reply.completion_tokens
        return reply

    def _path(self, suffix: str) -> str:
        _scheme, _host, _port, prefix = self._parts()
        return f"{prefix}{suffix}" if prefix else suffix

    def _post(self, path: str, body: bytes,
              timeout: float | None) -> tuple[bytes, int]:
        """发 POST；连接被服务端关掉（keep-alive 超时）时换一条重试一次。"""
        last: Exception | None = None
        for attempt in (0, 1):
            conn = self._acquire()
            healthy = False
            try:
                conn.timeout = timeout or self.timeout
                conn.request("POST", path, body=body, headers=self._headers())
                resp = conn.getresponse()
                raw = resp.read()
                if (resp.getheader("Content-Encoding") or "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                healthy = True
                return raw, resp.status
            except (http.client.RemoteDisconnected, http.client.CannotSendRequest,
                    ConnectionResetError, BrokenPipeError, ConnectionAbortedError) as exc:
                last = exc
                continue
            except Exception as exc:  # noqa: BLE001
                last = exc
                break
            finally:
                if healthy:
                    self._release(conn)
                else:
                    self._hard_close(conn)
                    self._sem.release()
        if isinstance(last, (TimeoutError,)):
            raise LLMError("请求超时（模型太慢或地址不通）")
        self.usage["last_error"] = f"{type(last).__name__}: {last}"[:160]
        raise LLMError(f"{type(last).__name__}: {last}")

    @staticmethod
    def _decode(raw: bytes, status: int) -> dict:
        text = raw.decode("utf-8", "replace")
        if status >= 400:
            raise LLMError(_friendly_error(status, text))
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMError(f"返回的不是 JSON：{text[:120]}") from exc

    # ------------------------------------------------------------------
    def list_models(self) -> list[str]:
        """拉模型列表：OpenAI 兼容 /models；Ollama 原生 /api/tags 兜底。"""
        scheme, host, port, prefix = self._parts()
        default_port = 443 if scheme == "https" else 80
        netloc = host if port == default_port else f"{host}:{port}"
        origin = f"{scheme}://{netloc}"
        items = self._get_models(f"{origin}{prefix}/models")
        if items:
            return items
        return self._get_models(f"{origin}/api/tags", ollama=True)

    def _get_models(self, url: str, ollama: bool = False) -> list[str]:
        req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                   **({"Authorization": f"Bearer {self.key}"}
                                                      if self.key else {})})
        try:
            with urllib.request.urlopen(req, timeout=min(self.timeout, 8.0)) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            return []
        if ollama:
            return [str(m.get("name")) for m in (data.get("models") or []) if m.get("name")]
        return [str(m.get("id")) for m in (data.get("data") or []) if m.get("id")]


@dataclass
class Reply:
    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency: float = 0.0
    model: str = ""


# ----------------------------------------------------------------------
def client_from(cfg: Config) -> LLMClient:
    s = effective(cfg)
    return LLMClient(s.base, s.key, s.model, s.timeout, s.temperature, s.max_tokens,
                     s.extra)


def test_connection(cfg: Config, text: str = SAMPLE) -> tuple[bool, str]:
    """用一句真实短句试翻，返回 (成功, 说明)。UI 的「测试」按钮用它。"""
    s = effective(cfg)
    if not s.base:
        return False, "没填接口地址"
    if not s.model:
        return False, "没填模型名"
    if s.preset.needs_key and not s.key:
        return False, "这个服务要填 API token"
    client = LLMClient(s.base, s.key, s.model, s.timeout, s.temperature, s.max_tokens,
                       s.extra)
    try:
        reply = client.chat(system_prompt("zh-Hans"), text)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"[:180]
    finally:
        client.close()
    tokens = reply.prompt_tokens + reply.completion_tokens
    return True, (f"{reply.latency * 1000:.0f}ms · {tokens} tokens · "
                  f"「{text}」→「{reply.text}」")
