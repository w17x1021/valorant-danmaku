"""翻译引擎设置：本地模型 / 在线模型（OpenAI 兼容接口）。

放进一个独立窗口，而不是塞进「设置」：这里的字段多、还要测试连接和拉模型列表，
塞进去会把设置页撑爆。
"""
from __future__ import annotations

import dataclasses
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from .. import llm
from ..config import Config
from .theme import ACCENT_TEXT, BG, BORDER, CARD, FONT, GREEN, TEXT, TEXT_DIM, \
    TEXT_FAINT, YELLOW
from .widgets import RoundButton, RoundedWindow, label

WIDTH, HEIGHT = 600, 700

PRIORITY = {"大模型优先（质量优先）": True, "机翻优先（最快 ~0.2s）": False}


class LLMSettingsWindow(RoundedWindow):
    def __init__(self, master, app):
        self.app = app
        self.cfg: Config = app.cfg
        self._testing = False
        super().__init__(master, "翻译引擎 · 本地 / 在线模型", WIDTH, HEIGHT,
                         on_close=self.destroy, bg_fill=BG)
        self._build()
        self._refresh_status()

    # ------------------------------------------------------------------
    def _row(self, parent, row: int, text: str) -> None:
        label(parent, text, size=9, color=TEXT_DIM, bg=CARD).grid(
            row=row, column=0, sticky="e", padx=(0, 10), pady=5)

    def _build(self) -> None:
        body = tk.Frame(self.body, bg=BG)
        body.pack(fill="both", expand=True, padx=18, pady=10)

        head = tk.Frame(body, bg=BG)
        head.pack(fill="x")
        label(head, "翻译引擎", size=12, color=TEXT, bold=True, bg=BG).pack(side="left")
        self.state_lbl = label(head, "", size=8, color=ACCENT_TEXT, bg=BG)
        self.state_lbl.pack(side="right")

        self.hint = label(body, "大模型只负责「翻译」这一件事：队友的话 → 中文字幕，"
                                "你说的中文 → 日/英。失败会自动退回免费机翻。",
                          size=8, color=TEXT_FAINT, bg=BG, wraplength=WIDTH - 60,
                          justify="left")
        self.hint.pack(anchor="w", pady=(2, 8))

        card = tk.Frame(body, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        card.pack(fill="x")
        frm = tk.Frame(card, bg=CARD, padx=14, pady=12)
        frm.pack(fill="x")

        r = 0
        self.enabled_var = tk.BooleanVar(value=bool(self.cfg.llm_enabled))
        tk.Checkbutton(frm, text="启用大模型翻译（关闭则只用免费机翻）",
                       variable=self.enabled_var, command=self._refresh_status,
                       bg=CARD, fg=TEXT, activebackground=CARD, activeforeground=TEXT,
                       selectcolor=CARD, font=(FONT, 9), bd=0,
                       highlightthickness=0).grid(
            row=r, column=0, columnspan=3, sticky="w", pady=(0, 6))
        r += 1

        self._row(frm, r, "引擎")
        self.preset_var = tk.StringVar()
        self.preset_box = ttk.Combobox(frm, textvariable=self.preset_var, state="readonly",
                                       width=34, values=[p.label for p in llm.PRESETS])
        self.preset_box.grid(row=r, column=1, columnspan=2, sticky="ew", pady=4)
        self.preset_box.bind("<<ComboboxSelected>>", self._on_preset)
        r += 1

        self._row(frm, r, "接口地址")
        base = self.cfg.llm_base or llm.PRESET_BY_ID.get(
            self.cfg.llm_preset, llm.PRESETS[0]).base
        self.base_var = tk.StringVar(value=base)
        ttk.Entry(frm, textvariable=self.base_var, width=40).grid(
            row=r, column=1, columnspan=2, sticky="ew", pady=4)
        r += 1

        self._row(frm, r, "模型名")
        model = self.cfg.llm_model or llm.PRESET_BY_ID.get(
            self.cfg.llm_preset, llm.PRESETS[0]).model
        self.model_var = tk.StringVar(value=model)
        self.model_box = ttk.Combobox(frm, textvariable=self.model_var, width=28,
                                      values=[model] if model else [])
        self.model_box.grid(row=r, column=1, sticky="ew", pady=4)
        RoundButton(frm, "拉取列表", command=self._fetch_models, width=76, height=26,
                    kind="ghost", bg=CARD, font_size=8).grid(row=r, column=2,
                                                             padx=(6, 0), sticky="w")
        r += 1

        self._row(frm, r, "API token")
        self.key_var = tk.StringVar(value=self.cfg.llm_key)
        self.key_entry = ttk.Entry(frm, textvariable=self.key_var, width=40, show="*")
        self.key_entry.grid(row=r, column=1, columnspan=2, sticky="ew", pady=4)
        r += 1

        self.key_hint = label(frm, "", size=8, color=TEXT_FAINT, bg=CARD)
        self.key_hint.grid(row=r, column=1, columnspan=2, sticky="w")
        r += 1

        self._row(frm, r, "优先级")
        self.priority_var = tk.StringVar(
            value="大模型优先（质量优先）" if self.cfg.llm_first else "机翻优先（最快 ~0.2s）")
        ttk.Combobox(frm, textvariable=self.priority_var, state="readonly", width=26,
                     values=list(PRIORITY)).grid(row=r, column=1, sticky="w", pady=4)
        r += 1

        self._row(frm, r, "超时(秒)")
        self.timeout_var = tk.StringVar(value=f"{float(self.cfg.llm_timeout):.0f}")
        ttk.Entry(frm, textvariable=self.timeout_var, width=8).grid(
            row=r, column=1, sticky="w", pady=4)
        r += 1

        self._row(frm, r, "温度(0~1)")
        self.temp_var = tk.StringVar(value=f"{float(self.cfg.llm_temperature):.2f}")
        ttk.Entry(frm, textvariable=self.temp_var, width=8).grid(
            row=r, column=1, sticky="w", pady=4)
        r += 1

        self._row(frm, r, "最长输出 token")
        self.tokens_var = tk.StringVar(value=str(int(self.cfg.llm_max_tokens)))
        ttk.Entry(frm, textvariable=self.tokens_var, width=8).grid(
            row=r, column=1, sticky="w", pady=4)
        r += 1

        frm.columnconfigure(1, weight=1)

        # ---- 测试 + 结果 ----
        test_row = tk.Frame(body, bg=BG)
        test_row.pack(fill="x", pady=(10, 0))
        RoundButton(test_row, "测试连接", command=self._test, width=96, height=30,
                    kind="outline", bg=BG).pack(side="left")
        RoundButton(test_row, "获取模型列表", command=self._fetch_models, width=112,
                    height=30, kind="ghost", bg=BG).pack(side="left", padx=(8, 0))
        self.usage_lbl = label(test_row, "", size=8, color=TEXT_DIM, bg=BG)
        self.usage_lbl.pack(side="right")

        self.result = tk.Text(body, height=3, wrap="word", bd=0, bg=CARD,
                              fg=TEXT_DIM, font=(FONT, 8), highlightthickness=1,
                              highlightbackground=BORDER, padx=8, pady=6)
        self.result.pack(fill="x", pady=(8, 0))
        self.result.insert("1.0", "点「测试连接」会用一句真实短句试翻，显示耗时和 token。")
        self.result.configure(state="disabled")

        foot = tk.Frame(body, bg=BG)
        foot.pack(fill="x", side="bottom", pady=(10, 0))
        RoundButton(foot, "取消", command=self.destroy, width=84, height=32,
                    kind="ghost", bg=BG).pack(side="right", padx=(8, 0))
        RoundButton(foot, "保存并生效", command=self._save, width=120, height=32,
                    kind="primary", bg=BG).pack(side="right")

        self._apply_preset(self._current_preset(), fill=False)
        self._tick_usage()

    # ------------------------------------------------------------------
    def _current_preset(self) -> llm.Preset:
        for preset in llm.PRESETS:
            if preset.label == self.preset_var.get():
                return preset
        preset = llm.PRESET_BY_ID.get(str(self.cfg.llm_preset))
        if preset is None:
            preset = llm.PRESETS[0]
        self.preset_var.set(preset.label)
        return preset

    def _on_preset(self, _ev=None) -> None:
        self._apply_preset(self._current_preset(), fill=True)
        self._refresh_status()

    def _apply_preset(self, preset: llm.Preset, fill: bool) -> None:
        self.preset_var.set(preset.label)
        if fill:
            self.base_var.set(preset.base)
            self.model_var.set(preset.model)
            if preset.model:
                self.model_box.configure(values=[preset.model])
        local = preset.kind == "local"
        try:
            self.key_entry.configure(state="normal" if not local else "disabled")
        except tk.TclError:
            pass
        self.key_hint.configure(
            text=("本地模型不需要 token，留空即可" if local
                  else "去对应服务商的控制台创建 API key（只存在本机 config.json）"),
            fg=YELLOW if local else TEXT_FAINT)

    # ------------------------------------------------------------------
    def _draft(self) -> Config:
        """把界面上的值做成一份临时 config，用于测试/拉列表，不动原配置。"""
        cfg = dataclasses.replace(self.cfg)
        cfg.llm_preset = self._current_preset().id
        cfg.llm_base = self.base_var.get().strip()
        cfg.llm_model = self.model_var.get().strip()
        cfg.llm_key = self.key_var.get().strip()
        cfg.llm_enabled = bool(self.enabled_var.get())
        try:
            cfg.llm_timeout = max(1.0, float(self.timeout_var.get()))
        except ValueError:
            pass
        try:
            cfg.llm_temperature = max(0.0, min(1.0, float(self.temp_var.get())))
        except ValueError:
            pass
        try:
            cfg.llm_max_tokens = max(32, min(1024, int(self.tokens_var.get())))
        except ValueError:
            pass
        return cfg

    def _set_result(self, text: str, ok: bool | None = None) -> None:
        self.result.configure(state="normal")
        self.result.delete("1.0", "end")
        self.result.insert("1.0", text)
        self.result.configure(state="disabled",
                              fg=GREEN if ok else (TEXT_DIM if ok is None else "#e5484d"))

    def _test(self) -> None:
        if self._testing:
            return
        self._testing = True
        self._set_result("正在测试…")
        cfg = self._draft()

        def work() -> None:
            ok, info = llm.test_connection(cfg)
            self.after(0, lambda: self._after_test(ok, info))

        threading.Thread(target=work, daemon=True, name="llm-test").start()

    def _after_test(self, ok: bool, info: str) -> None:
        self._testing = False
        if ok:
            self._set_result("连接成功：" + info, True)
            self._refresh_status()
        else:
            self._set_result("连接失败：" + info, False)

    def _fetch_models(self) -> None:
        cfg = self._draft()
        settings = llm.effective(cfg)
        if not settings.base:
            self._set_result("先填接口地址", False)
            return
        self._set_result("正在拉模型列表…")
        client = llm.LLMClient(settings.base, settings.key, settings.model,
                               settings.timeout, settings.temperature, settings.max_tokens)

        def work() -> None:
            try:
                models = client.list_models()
            finally:
                client.close()
            self.after(0, lambda: self._after_models(models))

        threading.Thread(target=work, daemon=True, name="llm-models").start()

    def _after_models(self, models: list[str]) -> None:
        if not models:
            self._set_result("没拉到模型：地址不对、服务没开，或者要填 token", False)
            return
        current = self.model_var.get().strip()
        self.model_box.configure(values=models)
        if current not in models:
            self.model_var.set(models[0])
        self._set_result(f"拉到 {len(models)} 个模型：" + "、".join(models[:12]), True)

    # ------------------------------------------------------------------
    def _refresh_status(self) -> None:
        flags = []
        if self.enabled_var.get():
            flags.append("已启用")
        else:
            flags.append("未启用")
        self.state_lbl.configure(text=" · ".join(flags),
                                 fg=GREEN if self.enabled_var.get() else TEXT_FAINT)

    def _tick_usage(self) -> None:
        try:
            usage = getattr(self.app.translator, "llm_usage", {}) if self.app.translator else {}
            calls = int(usage.get("calls") or 0)
            prompt = int(usage.get("prompt") or 0)
            completion = int(usage.get("completion") or 0)
            total = prompt + completion
            text = (f"本次运行：{calls} 次调用 · {total} tokens"
                    f"（输入 {prompt} / 输出 {completion}）")
            err = str(usage.get("last_error") or "")
            if err:
                text += f"  ·  上次失败：{err[:40]}"
            self.usage_lbl.configure(text=text)
            self.after(2000, self._tick_usage)
        except tk.TclError:
            pass

    # ------------------------------------------------------------------
    def _save(self) -> None:
        cfg = self._draft()
        preset = self._current_preset()
        if cfg.llm_enabled:
            if not cfg.llm_base:
                messagebox.showwarning("还差一步", "没填接口地址", parent=self)
                return
            if not cfg.llm_model:
                messagebox.showwarning("还差一步", "没填模型名", parent=self)
                return
            if preset.needs_key and not cfg.llm_key:
                messagebox.showwarning("还差一步", f"{preset.label} 需要 API token", parent=self)
                return

        for name in ("llm_enabled", "llm_preset", "llm_base", "llm_model", "llm_key",
                     "llm_timeout", "llm_temperature", "llm_max_tokens"):
            setattr(self.cfg, name, getattr(cfg, name))
        self.cfg.llm_first = PRIORITY.get(self.priority_var.get(), True)
        # 兼容旧字段：老版本读 openai_*，同步一份
        self.cfg.openai_base = self.cfg.llm_base or self.cfg.openai_base
        self.cfg.openai_model = self.cfg.llm_model or self.cfg.openai_model
        self.cfg.openai_key = self.cfg.llm_key
        self.cfg.save()
        try:
            self.app.reload_translator()
        except Exception as exc:  # noqa: BLE001
            messagebox.showwarning("已保存", f"重新加载翻译器失败：{exc}", parent=self)
        toast = getattr(self.app, "toast", None)
        if callable(toast):
            toast("翻译引擎已更新")
        else:
            self.app.panel.set_status("翻译引擎已更新")
        self.destroy()
