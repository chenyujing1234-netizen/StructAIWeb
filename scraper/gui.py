"""StructAIWeb 桌面应用（Tkinter）。

特点：
- 主线程跑 Tk mainloop；后台线程跑 Playwright async 流水线。
- 通过 queue.Queue 把事件从后台线程传给主线程（GUI 线程安全）。
- 登录拦截：后台线程发 ``login_required`` 事件，GUI 弹出"我已登录"按钮；
  用户点按钮触发 ``threading.Event.set()``，后台线程继续。
- 字段实时显示：每抓到一个新页面后台都会发 ``data_update`` 事件，
  GUI 立刻刷新右侧字段表格。

启动：
    python -m scraper.gui
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
from dataclasses import asdict
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Any, Optional
from urllib.parse import urlparse

from .browser import (
    find_chromium_executable,
    is_cdp_ready,
    launch_debug_browser,
    wait_for_cdp_ready,
)
from .logger import (
    get_async_exception_handler,
    get_log_dir,
    get_log_path,
    get_logger,
    setup_logging,
)
from .runner import LLM_PRESETS, RunOptions, TrainOptions, run_scrape, run_train_vision
from .settings import GuiSettings, load_settings, save_settings, settings_path
from . import vision_locator


log = get_logger("scraper.gui")


# 启发式 result schema 里我们要在表格里展示的字段顺序
DISPLAY_FIELDS: list[tuple[str, str]] = [
    ("name", "工具名称 (name)"),
    ("logo_url", "Logo URL"),
    ("tagline", "Slogan (tagline)"),
    ("description", "详细介绍 (description)"),
    ("developer", "开发商 (developer)"),
    ("is_free", "是否免费 (is_free)"),
    ("pricing_info", "定价说明 (pricing_info)"),
    ("sub_capbility_list", "子功能列表 (sub_capbility_list)"),
    ("usability_score", "易用性评分 (usability_score)"),
    ("usability_describe", "易用性评分理由"),
    ("effect_score", "效果评分 (effect_score)"),
    ("effect_describe", "效果评分理由"),
    ("price_score", "价格评分 (price_score)"),
    ("price_describe", "价格评分理由"),
]


def _fmt_value(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "是" if v else "否"
    if isinstance(v, list):
        if not v:
            return "[]"
        if v and isinstance(v[0], dict):
            return "; ".join(
                f"{item.get('capbility', '')}: {item.get('descript', '')}" for item in v
            )
        return ", ".join(str(x) for x in v)
    return str(v)


class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("StructAIWeb · AI SaaS 信息爬虫")
        self.root.geometry("1180x780")
        self.root.minsize(960, 640)

        # 拦截 tkinter callback 里的未处理异常，全部送进日志
        self.root.report_callback_exception = self._on_tk_exception

        # 窗口关闭 = 触发 on_quit（统一收口，方便记日志）
        self.root.protocol("WM_DELETE_WINDOW", self.on_quit)

        # 线程通信
        self.event_queue: "queue.Queue[tuple[str, dict]]" = queue.Queue()
        self.login_ack_event = threading.Event()
        self.worker_thread: Optional[threading.Thread] = None
        self.worker_loop: Optional[asyncio.AbstractEventLoop] = None
        self.running = False
        self.last_login_url: Optional[str] = None
        self.browser_proc = None  # GUI 帮用户启动的浏览器子进程

        # 数据状态
        self.current_data: dict = {}
        self.visited_pages: list[str] = []
        self.last_result: Optional[dict] = None
        # 标记：本次 run 结束后是否要自动保存结果到 output/。
        # 由「🚀 一键结构化分析」按钮设为 True；用户直接调 on_start（如果将来有其它入口）默认不自动保存。
        self._auto_save_after_run: bool = False

        # 持久化的用户偏好（上次填的 URL / Provider / API Key 等）
        try:
            self.settings: GuiSettings = load_settings()
        except Exception:
            log.exception("load_settings 异常，回退到默认设置")
            self.settings = GuiSettings()
        # 记下当前 provider，用于"切换到另一个 provider 时把旧 key 存回去"
        self._last_provider: str = self.settings.llm_provider or "none"

        try:
            self._build_ui()
        except Exception:
            log.exception("构建 UI 时发生异常")
            raise
        self.root.after(100, self._poll_events)
        log.info("GUI 已就绪。窗口尺寸=%sx%s 日志文件=%s",
                 self.root.winfo_screenwidth(), self.root.winfo_screenheight(),
                 get_log_path())

    # ---------- UI 布局 ----------

    def _build_ui(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("vista")  # Windows 自带
        except tk.TclError:
            pass

        # 顶部：URL + 参数
        top = ttk.Frame(self.root, padding=(10, 8))
        top.pack(fill=tk.X)

        ttk.Label(top, text="目标 URL:").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.url_var = tk.StringVar(value=self.settings.url)
        url_entry = ttk.Entry(top, textvariable=self.url_var, width=60)
        url_entry.grid(row=0, column=1, sticky="we", padx=(0, 6))

        ttk.Label(top, text="CDP:").grid(row=0, column=2, sticky="w", padx=(8, 4))
        self.cdp_var = tk.StringVar(value=self.settings.cdp_endpoint)
        ttk.Entry(top, textvariable=self.cdp_var, width=22).grid(row=0, column=3, padx=(0, 6))

        ttk.Label(top, text="最多页数:").grid(row=0, column=4, sticky="w", padx=(8, 4))
        self.max_pages_var = tk.IntVar(value=self.settings.max_pages)
        ttk.Spinbox(top, from_=1, to=30, textvariable=self.max_pages_var, width=4).grid(
            row=0, column=5, padx=(0, 6)
        )

        # 第二行：LLM 配置
        ttk.Label(top, text="LLM Provider:").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=(8, 0))
        self.llm_provider_var = tk.StringVar(value=self.settings.llm_provider or "none")
        provider_combo = ttk.Combobox(
            top,
            textvariable=self.llm_provider_var,
            values=["none", "dashscope", "openai", "deepseek", "custom"],
            width=12,
            state="readonly",
        )
        provider_combo.grid(row=1, column=1, sticky="w", pady=(8, 0))
        provider_combo.bind("<<ComboboxSelected>>", self._on_provider_change)

        ttk.Label(top, text="API Key:").grid(row=1, column=2, sticky="w", padx=(8, 4), pady=(8, 0))
        # 用上次保存的、对应当前 provider 的 key 作为默认值
        initial_key = self.settings.get_api_key(self.settings.llm_provider or "")
        self.llm_key_var = tk.StringVar(value=initial_key)
        self.llm_key_entry = ttk.Entry(top, textvariable=self.llm_key_var, width=44, show="*")
        self.llm_key_entry.grid(row=1, column=3, columnspan=2, sticky="we", pady=(8, 0))

        self.show_key_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            top, text="显示", variable=self.show_key_var, command=self._toggle_key_visibility
        ).grid(row=1, column=5, sticky="w", padx=(4, 0), pady=(8, 0))

        # 第三行：试用主功能（默认开启，每次只跑一次以评估真实效果）
        demo_row = ttk.Frame(top)
        demo_row.grid(row=2, column=0, columnspan=6, sticky="we", pady=(8, 0))
        self.try_demo_var = tk.BooleanVar(value=self.settings.try_demo)
        ttk.Checkbutton(
            demo_row,
            text="尝试使用主功能（评估效果与易用性，仅消耗一次积分）",
            variable=self.try_demo_var,
        ).pack(side=tk.LEFT)
        ttk.Label(demo_row, text="试用输入:", foreground="#555").pack(side=tk.LEFT, padx=(16, 4))
        self.demo_text_var = tk.StringVar(
            value=self.settings.demo_text or "你好，请用一句话介绍你自己。"
        )
        ttk.Entry(demo_row, textvariable=self.demo_text_var, width=46).pack(
            side=tk.LEFT, fill=tk.X, expand=True
        )

        # 第四行：视觉模型识别提交按钮（提高复杂前端上"该点哪个按钮"的命中率，
        # 首次会调用一次多模态 LLM，识别结果按域名+路径缓存到本地）
        vision_row = ttk.Frame(top)
        vision_row.grid(row=3, column=0, columnspan=6, sticky="we", pady=(8, 0))
        self.use_vision_var = tk.BooleanVar(value=self.settings.use_vision_locator)
        ttk.Checkbutton(
            vision_row,
            text="用视觉模型识别提交按钮（首次调用多模态 LLM，结果按站点缓存到 ~/.structaiweb/vision_cache.json）",
            variable=self.use_vision_var,
        ).pack(side=tk.LEFT)
        ttk.Label(vision_row, text="视觉模型:", foreground="#555").pack(side=tk.LEFT, padx=(16, 4))
        self.vision_model_var = tk.StringVar(
            value=self.settings.vision_model or "qwen-vl-max-latest"
        )
        ttk.Entry(vision_row, textvariable=self.vision_model_var, width=24).pack(side=tk.LEFT)
        ttk.Label(
            vision_row,
            text="（默认 qwen-vl-max-latest，跑在阿里百炼；OpenAI 可填 gpt-4o；智谱可填 glm-4v）",
            foreground="#888",
        ).pack(side=tk.LEFT, padx=(8, 0))

        # 第五行：按钮 —— 主操作合并为「一键结构化分析」单一按钮，
        # 自动完成"启动浏览器 → 爬取 → 保存 JSON"全流程。其它按钮要么是独立功能
        # （高精度训练），要么是辅助操作（清空日志/重置配置等）。
        btns = ttk.Frame(top)
        btns.grid(row=4, column=0, columnspan=6, sticky="we", pady=(10, 0))

        # 主按钮：醒目大号，蓝底白字。变量名仍叫 start_btn 是为了兼容
        # 现有的 self.start_btn.config(...) 调用（爬取过程中状态/文字切换）。
        self.start_btn = tk.Button(
            btns,
            text="🚀 一键结构化分析",
            command=self.on_one_click_analyze,
            bg="#2563eb",
            fg="white",
            activebackground="#1d4ed8",
            activeforeground="white",
            font=("Microsoft YaHei", 10, "bold"),
            relief="flat",
            padx=18,
            pady=6,
            cursor="hand2",
        )
        self.start_btn.pack(side=tk.LEFT, padx=(0, 8))

        # 独立功能：高精度训练（不能跟主流程合并，token 消耗模式不一样）
        self.train_btn = ttk.Button(
            btns, text="训练视觉指纹（高精度）", command=self.on_train_vision
        )
        self.train_btn.pack(side=tk.LEFT, padx=(0, 6))

        # 批量操作：从 url_list.txt 读取多个 URL，串行跑「一键分析」或「视觉指纹训练」
        self.batch_btn = ttk.Button(
            btns, text="批量操作...", command=self.on_batch_operate
        )
        self.batch_btn.pack(side=tk.LEFT, padx=(0, 12))

        # 辅助按钮组：放在主按钮右边，用较小的样式
        # 「另存为...」：自动保存已经写入 output/，这个按钮是"想存到别处再点"用的
        self.save_btn = ttk.Button(btns, text="另存为...", command=self.on_save, state="disabled")
        self.save_btn.pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(btns, text="清空日志", command=self._clear_log).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(btns, text="打开日志", command=self.on_open_log).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(btns, text="重置配置...", command=self.on_reset_settings).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        ttk.Button(btns, text="退出", command=self.on_quit).pack(side=tk.RIGHT)

        top.columnconfigure(1, weight=1)
        top.columnconfigure(3, weight=1)

        # 中间分两栏
        middle = ttk.Frame(self.root, padding=(10, 4))
        middle.pack(fill=tk.BOTH, expand=True)

        paned = ttk.PanedWindow(middle, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True)

        # 左：日志
        left_frame = ttk.LabelFrame(paned, text="执行日志", padding=4)
        self.log_widget = scrolledtext.ScrolledText(
            left_frame, wrap=tk.WORD, font=("Consolas", 9), height=20
        )
        self.log_widget.pack(fill=tk.BOTH, expand=True)
        self.log_widget.tag_config("info", foreground="#222")
        self.log_widget.tag_config("warn", foreground="#b45309")
        self.log_widget.tag_config("err", foreground="#b91c1c")
        self.log_widget.tag_config("ok", foreground="#15803d")
        self.log_widget.tag_config("login", foreground="#ffffff", background="#b91c1c")
        paned.add(left_frame, weight=1)

        # 右：已抓字段
        right_frame = ttk.LabelFrame(paned, text="已抓字段（随爬取实时更新）", padding=4)
        cols = ("field", "value")
        self.fields_tree = ttk.Treeview(right_frame, columns=cols, show="headings", height=18)
        self.fields_tree.heading("field", text="字段")
        self.fields_tree.heading("value", text="值")
        self.fields_tree.column("field", width=170, anchor="w", stretch=False)
        self.fields_tree.column("value", width=320, anchor="w", stretch=True)
        # 双击单元格弹窗显示完整值
        self.fields_tree.bind("<Double-1>", self._show_field_detail)
        sb = ttk.Scrollbar(right_frame, orient="vertical", command=self.fields_tree.yview)
        self.fields_tree.configure(yscrollcommand=sb.set)
        self.fields_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        paned.add(right_frame, weight=1)
        self._init_fields_tree()

        # 状态栏
        status_bar = ttk.Frame(self.root, padding=(10, 4))
        status_bar.pack(fill=tk.X)
        self.status_var = tk.StringVar(value="就绪。请确保已用 start_chrome.bat 启动调试 Chrome。")
        ttk.Label(status_bar, textvariable=self.status_var, anchor="w").pack(
            side=tk.LEFT, fill=tk.X, expand=True
        )
        self.progress = ttk.Progressbar(status_bar, mode="determinate", length=180, maximum=100)
        self.progress.pack(side=tk.RIGHT)

        # 登录提示横幅（默认隐藏）
        self.login_banner = tk.Frame(self.root, bg="#fff7ed", bd=2, relief="ridge")
        self.login_msg_var = tk.StringVar(value="")
        login_label = tk.Label(
            self.login_banner,
            textvariable=self.login_msg_var,
            bg="#fff7ed",
            fg="#7c2d12",
            font=("Microsoft YaHei", 10, "bold"),
            anchor="w",
            justify="left",
            padx=10,
            pady=10,
        )
        login_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.login_ok_btn = tk.Button(
            self.login_banner,
            text="我已完成登录，继续抓取",
            bg="#15803d",
            fg="white",
            font=("Microsoft YaHei", 10, "bold"),
            relief="flat",
            padx=14,
            pady=8,
            command=self._on_login_done,
        )
        self.login_ok_btn.pack(side=tk.RIGHT, padx=(6, 10), pady=8)
        self.login_skip_btn = tk.Button(
            self.login_banner,
            text="跳过登录",
            bg="#9ca3af",
            fg="white",
            relief="flat",
            padx=10,
            pady=6,
            command=self._on_login_done,
        )
        self.login_skip_btn.pack(side=tk.RIGHT, padx=(0, 4), pady=8)
        # 默认不显示
        # self.login_banner.pack(fill=tk.X, padx=10, pady=(0, 10))  # 用的时候才 pack

    def _toggle_key_visibility(self) -> None:
        if self.show_key_var.get():
            self.llm_key_entry.config(show="")
        else:
            self.llm_key_entry.config(show="*")

    def _on_provider_change(self, _event=None) -> None:
        """切到另一个 provider 时，自动把它对应的 API Key 回填到输入框。

        在切换前先把当前输入框里的 key 写回旧 provider，避免没按"开始爬取"就丢失。
        """

        new_provider = (self.llm_provider_var.get() or "none").strip()
        old_provider = getattr(self, "_last_provider", self.settings.llm_provider)
        if old_provider and old_provider != new_provider:
            self.settings.set_api_key(old_provider, self.llm_key_var.get())
        self._last_provider = new_provider
        new_key = self.settings.get_api_key(new_provider)
        self.llm_key_var.set(new_key)
        log.info(
            "provider 切换 %s -> %s, 回填 key=%s",
            old_provider, new_provider, "***" if new_key else "(empty)",
        )

    # ---------- 设置持久化 ----------

    def _collect_settings(self) -> GuiSettings:
        """把当前表单值收集成一份 GuiSettings（基于 self.settings 增量更新）。"""

        s = self.settings
        s.url = self.url_var.get().strip() or s.url
        s.cdp_endpoint = self.cdp_var.get().strip() or s.cdp_endpoint
        try:
            s.max_pages = int(self.max_pages_var.get())
        except (TypeError, tk.TclError, ValueError):
            pass
        s.llm_provider = (self.llm_provider_var.get() or "none").strip()
        # 把当前输入框里的 key 写到当前 provider 的桶里
        s.set_api_key(s.llm_provider, self.llm_key_var.get())
        s.try_demo = bool(self.try_demo_var.get())
        s.demo_text = self.demo_text_var.get().strip() or s.demo_text
        s.use_vision_locator = bool(self.use_vision_var.get())
        s.vision_model = (self.vision_model_var.get() or "").strip() or s.vision_model
        return s

    def _persist_settings(self) -> None:
        """收集 + 落盘。出错只记日志，不打扰用户。"""

        try:
            snapshot = self._collect_settings()
            save_settings(snapshot)
        except Exception:
            log.exception("保存用户设置失败")

    def _init_fields_tree(self) -> None:
        self.fields_tree.delete(*self.fields_tree.get_children())
        for key, label in DISPLAY_FIELDS:
            self.fields_tree.insert("", tk.END, iid=key, values=(label, ""))

    def _show_field_detail(self, event: tk.Event) -> None:
        item = self.fields_tree.identify_row(event.y)
        if not item:
            return
        label = self.fields_tree.set(item, "field")
        raw_value = self.current_data.get(item)
        if isinstance(raw_value, (list, dict)):
            text = json.dumps(raw_value, ensure_ascii=False, indent=2)
        else:
            text = "" if raw_value is None else str(raw_value)
        top = tk.Toplevel(self.root)
        top.title(f"详情 · {label}")
        top.geometry("700x420")
        sw = scrolledtext.ScrolledText(top, wrap=tk.WORD, font=("Microsoft YaHei", 10))
        sw.pack(fill=tk.BOTH, expand=True)
        sw.insert("1.0", text)
        sw.configure(state="disabled")

    # ---------- 用户操作 ----------

    def on_launch_browser(self) -> None:
        """启动一个带调试端口的浏览器窗口（前台、有头）。"""

        cdp = self.cdp_var.get().strip() or "http://127.0.0.1:9222"
        port = self._port_from_cdp(cdp)
        log.info("on_launch_browser: cdp=%s port=%s", cdp, port)

        if self.browser_proc is not None and self.browser_proc.poll() is None:
            log.info("调试浏览器已在运行 pid=%s", self.browser_proc.pid)
            messagebox.showinfo("提示", "调试浏览器已经在运行中。")
            return

        exe = find_chromium_executable()
        log.info("find_chromium_executable -> %s", exe)
        if not exe:
            messagebox.showerror(
                "未找到浏览器",
                "系统中没找到 chrome.exe 或 msedge.exe。\n"
                "请先安装 Google Chrome 或 Microsoft Edge。",
            )
            return

        try:
            proc, exe_used = launch_debug_browser(port=port, headless=False)
        except Exception:
            log.exception("启动调试浏览器失败")
            messagebox.showerror("启动失败", "启动浏览器异常，详情见日志文件。")
            return

        self.browser_proc = proc
        log.info("调试浏览器已启动 exe=%s pid=%s port=%s", exe_used, proc.pid, port)
        self._append_log(f"已启动调试浏览器: {exe_used} (pid={proc.pid})", "ok")
        self._append_log(f"调试端口: {port}", "info")
        self._append_log(
            "→ 在新弹出的浏览器窗口里打开目标网站并登录；登录态会保存到独立的 user-data-dir。",
            "info",
        )
        self.status_var.set("调试浏览器已启动，请在浏览器窗口内登录目标网站。")

    def _port_from_cdp(self, cdp_endpoint: str) -> int:
        try:
            return int(urlparse(cdp_endpoint).port or 9222)
        except Exception:
            return 9222

    def on_one_click_analyze(self) -> None:
        """主按钮入口：一键完成"启动浏览器 → 爬取 → 自动保存 JSON"全流程。

        相比直接调 on_start，这里：
        - 不会弹"是否帮你启动浏览器？"的询问对话框（自动启动）
        - 爬取结束后自动写一份 JSON 到 ``output/<host>_<timestamp>.json``
        - 用户仍可点「另存为...」按钮把同一份结果另存到其它路径
        """

        self._auto_save_after_run = True
        self.on_start(auto_launch_browser=True)

    def on_start(self, *, auto_launch_browser: bool = False) -> None:
        if self.running:
            messagebox.showinfo("提示", "已有任务在运行中。")
            return
        url = self.url_var.get().strip()
        if not url:
            messagebox.showwarning("提示", "请先填写目标 URL。")
            return
        if not url.startswith("http"):
            url = "https://" + url
            self.url_var.set(url)
        log.info(
            "on_start: url=%s cdp=%s max_pages=%s llm_provider=%s key=%s auto_launch=%s",
            url,
            self.cdp_var.get(),
            self.max_pages_var.get(),
            self.llm_provider_var.get(),
            "***" if self.llm_key_var.get() else "(empty)",
            auto_launch_browser,
        )

        cdp = self.cdp_var.get().strip() or "http://127.0.0.1:9222"

        # 没探测到调试浏览器 → 自动启动（或在非一键模式下询问用户）
        if not self._is_cdp_ready_sync(cdp):
            if not find_chromium_executable():
                messagebox.showerror(
                    "未检测到调试浏览器",
                    f"无法连接 {cdp}，且系统未安装 Chrome/Edge。\n"
                    "请先用 start_chrome.bat 手动启动调试浏览器。",
                )
                self._auto_save_after_run = False
                return
            if not auto_launch_browser:
                ans = messagebox.askyesno(
                    "未检测到调试浏览器",
                    f"无法连接 {cdp}。\n\n"
                    "是否帮你启动一个调试浏览器窗口？\n"
                    "（启动后请在浏览器里打开目标网站并登录，然后回到这里继续）",
                )
                if not ans:
                    self._append_log("用户取消自动启动浏览器。请手动用 start_chrome.bat 启动后再试。", "warn")
                    self._auto_save_after_run = False
                    return
            try:
                port = self._port_from_cdp(cdp)
                proc, exe_used = launch_debug_browser(port=port, headless=False)
                self.browser_proc = proc
                self._append_log(f"已启动调试浏览器: {exe_used} (端口 {port})", "ok")
                if auto_launch_browser:
                    self._append_log(
                        "→ 如果目标网站需要登录，请先在新弹出的浏览器里完成登录；"
                        "爬取过程中若触发登录拦截，本界面会自动暂停并显示提示横幅。",
                        "info",
                    )
                self.status_var.set("调试浏览器已启动，等待端口就绪…")
            except Exception as exc:
                messagebox.showerror("启动失败", str(exc))
                self._auto_save_after_run = False
                return
            # 等端口可用，但不阻塞 mainloop——直接进入爬取流程，runner 内部会再 probe 一次
            # （probe 失败会 raise，被 GUI 显示成错误）

        try_demo = bool(self.try_demo_var.get())
        use_vision = bool(self.use_vision_var.get())

        opts = RunOptions(
            url=url,
            cdp_endpoint=cdp,
            max_pages=int(self.max_pages_var.get()),
            llm_provider=self.llm_provider_var.get() or "none",
            llm_api_key=self.llm_key_var.get().strip(),
            login_wait_seconds=600.0,
            try_demo=try_demo,
            demo_text=self.demo_text_var.get().strip() or "你好，请用一句话介绍你自己。",
            # GUI 模式：抓完之后**不关 Tab**，让用户能继续在浏览器里看
            keep_browser_open=True,
            use_vision_locator=use_vision,
            vision_model=(self.vision_model_var.get() or "").strip(),
            # vision_base_url / vision_api_key 留空 → runner 自动复用 llm_*
        )

        # 启动前保存一次设置，下次进 GUI 直接回填
        self._persist_settings()

        # 清屏 / 重置
        self._clear_log()
        self._init_fields_tree()
        self.current_data = {}
        self.last_result = None
        self.visited_pages = []
        self.save_btn.config(state="disabled")
        self.progress["value"] = 0
        self.progress["maximum"] = opts.max_pages
        self.running = True
        self.start_btn.config(state="disabled", text="爬取中…")
        self.status_var.set(f"正在爬取: {opts.url}")
        self._append_log(f"开始爬取: {opts.url}", "ok")
        self._append_log(f"CDP endpoint: {opts.cdp_endpoint}", "info")
        if opts.llm_provider != "none":
            self._append_log(f"LLM Provider: {opts.llm_provider}", "info")

        self.worker_thread = threading.Thread(
            target=self._run_worker, args=(opts,), daemon=True
        )
        self.worker_thread.start()

    def _is_cdp_ready_sync(self, endpoint: str) -> bool:
        """主线程上做一次同步 CDP 探测。"""

        try:
            return asyncio.run(is_cdp_ready(endpoint))
        except Exception:
            return False

    # ---------- 高精度训练视觉指纹 ----------

    def on_train_vision(self) -> None:
        """弹一个对话框收集训练参数，启动训练 worker。"""

        if self.running:
            messagebox.showinfo("提示", "已有任务在运行中，请等它跑完再训练。")
            return

        url = (self.url_var.get() or "").strip()
        if not url:
            messagebox.showwarning("提示", "请先填写目标 URL（建议直接填主功能页，如 .../create）。")
            return
        if not url.startswith("http"):
            url = "https://" + url
            self.url_var.set(url)

        # vision 配置必须齐全才能训练；用 _resolve_vision_cfg 同款逻辑预检
        provider = (self.llm_provider_var.get() or "none").strip()
        api_key = (self.llm_key_var.get() or "").strip()
        vision_model = (self.vision_model_var.get() or "qwen-vl-max-latest").strip()
        if not api_key:
            messagebox.showwarning(
                "缺少 API Key",
                "训练需要调用多模态视觉模型，请先填写 API Key（同 LLM Provider）。",
            )
            return
        if provider == "none":
            messagebox.showwarning(
                "缺少 Provider",
                "请选择 LLM Provider（例如 dashscope），训练流程会复用同一个 Key/Endpoint。",
            )
            return

        # 用一个 Toplevel 对话框收集训练专属参数
        dlg = tk.Toplevel(self.root)
        dlg.title("训练视觉指纹（高精度）")
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.geometry("520x320")
        dlg.resizable(False, False)

        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)

        ttk.Label(body, text="训练目标 URL（建议直接是主功能页）:").grid(
            row=0, column=0, columnspan=2, sticky="w"
        )
        train_url_var = tk.StringVar(value=url)
        ttk.Entry(body, textvariable=train_url_var, width=58).grid(
            row=1, column=0, columnspan=2, sticky="we", pady=(2, 10)
        )

        ttk.Label(body, text="采样次数（每次会调用一次多模态 LLM）:").grid(
            row=2, column=0, sticky="w"
        )
        samples_var = tk.IntVar(value=3)
        ttk.Spinbox(body, from_=1, to=6, textvariable=samples_var, width=4).grid(
            row=2, column=1, sticky="w", padx=(8, 0)
        )

        auto_cta_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            body,
            text="训练前先尝试点击主 CTA 跳到主功能页（如果上面填的是入口而非主功能页）",
            variable=auto_cta_var,
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(10, 0))

        ttk.Label(body, text="试用文本（影响模型对按钮语义的判断）:").grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(10, 0)
        )
        demo_var = tk.StringVar(
            value=(self.demo_text_var.get() or "").strip()
            or "Hello, please introduce yourself in one sentence."
        )
        ttk.Entry(body, textvariable=demo_var, width=58).grid(
            row=5, column=0, columnspan=2, sticky="we", pady=(2, 10)
        )

        tip = ttk.Label(
            body,
            text=(
                f"将使用视觉模型: {vision_model}（来自 LLM Provider: {provider}）\n"
                "训练结果写入: ~/.structaiweb/vision_cache.json\n"
                "提示：训练只跑一次、不抓字段、不调 LLM 整合，会重复调用多模态模型多次。"
            ),
            foreground="#555",
            justify="left",
        )
        tip.grid(row=6, column=0, columnspan=2, sticky="w", pady=(8, 8))

        confirmed = {"ok": False}

        def _on_ok() -> None:
            confirmed["ok"] = True
            dlg.destroy()

        def _on_cancel() -> None:
            dlg.destroy()

        btn_row = ttk.Frame(body)
        btn_row.grid(row=7, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(btn_row, text="取消", command=_on_cancel).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(btn_row, text="开始训练", command=_on_ok).pack(side=tk.RIGHT)
        body.columnconfigure(0, weight=1)

        self.root.wait_window(dlg)
        if not confirmed["ok"]:
            return

        target_url = (train_url_var.get() or "").strip() or url
        if not target_url.startswith("http"):
            target_url = "https://" + target_url
        try:
            samples = max(1, min(int(samples_var.get()), 6))
        except (TypeError, tk.TclError, ValueError):
            samples = 3

        cdp = self.cdp_var.get().strip() or "http://127.0.0.1:9222"

        if not self._is_cdp_ready_sync(cdp):
            messagebox.showerror(
                "未检测到调试浏览器",
                f"无法连接 {cdp}。\n请先点击『启动调试浏览器』按钮或用 start_chrome.bat 启动。",
            )
            return

        opts = TrainOptions(
            url=target_url,
            cdp_endpoint=cdp,
            keep_browser_open=True,
            auto_click_cta=bool(auto_cta_var.get()),
            samples=samples,
            demo_text=(demo_var.get() or "").strip()
            or "Hello, please introduce yourself in one sentence.",
            llm_provider=provider,
            llm_api_key=api_key,
            vision_model=vision_model,
        )

        # 写入设置（vision_model / demo_text 等），下次进 GUI 也是这些值
        self._persist_settings()

        self._clear_log()
        self._append_log("=" * 60, "ok")
        self._append_log(
            f"开始训练视觉指纹（高精度）: url={target_url}", "ok"
        )
        self._append_log(
            f"采样次数={samples} · 视觉模型={vision_model} · 自动点 CTA={opts.auto_click_cta}",
            "info",
        )
        self.status_var.set(f"训练中: {target_url}")
        self.running = True
        self.start_btn.config(state="disabled")
        self.train_btn.config(state="disabled", text="训练中…")
        self.progress["value"] = 0
        self.progress["maximum"] = samples

        self.worker_thread = threading.Thread(
            target=self._run_train_worker, args=(opts,), daemon=True
        )
        self.worker_thread.start()

    # ---------- 批量操作 ----------

    def on_batch_operate(self) -> None:
        """弹对话框：从 url_list.txt 读 URL 清单，串行执行"一键分析"或"视觉训练"。"""

        if self.running:
            messagebox.showinfo("提示", "已有任务在运行中。")
            return

        # 默认从工作目录下的 url_list.txt 读
        default_path = Path("url_list.txt").resolve()
        provider = (self.llm_provider_var.get() or "none").strip()
        api_key = (self.llm_key_var.get() or "").strip()
        if provider == "none" or not api_key:
            messagebox.showwarning(
                "缺少 LLM 配置",
                "批量模式需要 LLM Provider + API Key（用于 LLM 整合 / 视觉模型）。\n"
                "请先在主界面选 Provider 并填好 API Key。",
            )
            return

        dlg = tk.Toplevel(self.root)
        dlg.title("批量操作")
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.geometry("680x520")
        dlg.resizable(True, True)

        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)

        # ---- 文件路径 ----
        ttk.Label(body, text="URL 清单文件：").grid(row=0, column=0, sticky="w")
        path_var = tk.StringVar(value=str(default_path))
        ttk.Entry(body, textvariable=path_var, width=58).grid(
            row=1, column=0, sticky="we", pady=(2, 4)
        )
        ttk.Button(
            body,
            text="选择文件...",
            command=lambda: self._batch_pick_file(path_var, preview_label),
        ).grid(row=1, column=1, sticky="w", padx=(8, 0), pady=(2, 4))

        # ---- 预览（多少行待处理） ----
        preview_label = ttk.Label(body, text="", foreground="#555", justify="left")
        preview_label.grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 12))

        # ---- 操作类型 ----
        ttk.Label(body, text="操作类型：").grid(row=3, column=0, sticky="w")
        task_var = tk.StringVar(value="analyze")
        task_row = ttk.Frame(body)
        task_row.grid(row=4, column=0, columnspan=2, sticky="w", pady=(2, 12))
        ttk.Radiobutton(
            task_row, text="🚀 一键结构化分析", variable=task_var, value="analyze"
        ).pack(side=tk.LEFT, padx=(0, 16))
        ttk.Radiobutton(
            task_row, text="🎯 视觉指纹训练（高精度）", variable=task_var, value="train"
        ).pack(side=tk.LEFT)

        # ---- 训练专属参数（只有 task=train 时生效） ----
        train_row = ttk.LabelFrame(body, text="训练参数（仅 \"视觉指纹训练\" 模式生效）", padding=8)
        train_row.grid(row=5, column=0, columnspan=2, sticky="we", pady=(0, 10))
        ttk.Label(train_row, text="每个站点的采样次数:").grid(row=0, column=0, sticky="w")
        samples_var = tk.IntVar(value=3)
        ttk.Spinbox(train_row, from_=1, to=6, textvariable=samples_var, width=4).grid(
            row=0, column=1, sticky="w", padx=(8, 16)
        )
        auto_cta_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            train_row,
            text="训练前先点击主 CTA（若清单里填的是入口而非主功能页）",
            variable=auto_cta_var,
        ).grid(row=0, column=2, sticky="w")

        # ---- 说明 ----
        ttk.Label(
            body,
            text=(
                "清单文件格式：每行两个字段——首字段是 0 (待处理) 或 1 (已处理)，第二字段是 URL。\n"
                "分隔符任意空白/制表/逗号/竖线均可。# 开头的行视为注释；空行忽略。\n"
                "\n"
                "执行规则：\n"
                "  • 只处理首字段为 0 的行；首字段为 1 的行整行跳过。\n"
                "  • 串行处理（一个跑完再跑下一个），失败不会中断后续 URL。\n"
                "  • 登录检测：每开始一个 URL 前先做登录检测；命中拦截会弹横幅停下来\n"
                "    等你在浏览器里登录完，再点『我已完成登录』继续。\n"
                "\n"
                "本工具不会修改 url_list.txt；完整结果会写到 output/batch_report_<时间戳>.json。"
            ),
            foreground="#666",
            justify="left",
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=(4, 8))

        # ---- 按钮 ----
        btn_row = ttk.Frame(body)
        btn_row.grid(row=7, column=0, columnspan=2, sticky="e", pady=(10, 0))
        confirmed = {"ok": False}

        def _on_ok() -> None:
            confirmed["ok"] = True
            dlg.destroy()

        ttk.Button(btn_row, text="取消", command=dlg.destroy).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(btn_row, text="开始批量执行", command=_on_ok).pack(side=tk.RIGHT)

        body.columnconfigure(0, weight=1)

        # 首次进入直接刷新预览
        self._batch_refresh_preview(path_var.get(), preview_label)
        # 用户改了路径文本框 → 也刷新一次（绑 KeyRelease）
        # 注意：Entry 是 ttk.Entry，没法直接 bind，要先 nametowidget 拿一下
        # 这里简单点：每秒轮询一次（最多持续到对话框关闭）
        def _watch_path() -> None:
            if not dlg.winfo_exists():
                return
            self._batch_refresh_preview(path_var.get(), preview_label)
            dlg.after(800, _watch_path)
        dlg.after(800, _watch_path)

        self.root.wait_window(dlg)
        if not confirmed["ok"]:
            return

        list_path = Path(path_var.get().strip())
        if not list_path.is_absolute():
            list_path = list_path.resolve()
        rows, issues = self._parse_url_list_file(list_path)
        pending = [(idx, url) for (idx, flag, url) in rows if flag == 0]
        if not pending:
            messagebox.showwarning(
                "无待处理 URL",
                f"在 {list_path} 中没有找到首字段为 0 的行。\n\n"
                + ("\n".join(issues[:5]) if issues else "（文件可能为空，或者全部都已标记为 1）"),
            )
            return

        # 收集模板参数
        try:
            max_pages = int(self.max_pages_var.get())
        except (TypeError, tk.TclError, ValueError):
            max_pages = 8
        cdp = self.cdp_var.get().strip() or "http://127.0.0.1:9222"
        vision_model = (self.vision_model_var.get() or "qwen-vl-max-latest").strip()
        demo_text = (self.demo_text_var.get() or "").strip() or "你好，请用一句话介绍你自己。"
        task = task_var.get()

        if task == "analyze":
            opts_template: dict = {
                "cdp_endpoint": cdp,
                "max_pages": max_pages,
                # 批量模式：登录拦截快速跳过，每个站点跑完关闭 tab
                "login_wait_seconds": 5.0,
                "keep_browser_open": False,
                "llm_provider": provider,
                "llm_api_key": api_key,
                "try_demo": bool(self.try_demo_var.get()),
                "demo_text": demo_text,
                "use_vision_locator": bool(self.use_vision_var.get()),
                "vision_model": vision_model,
            }
        else:  # train
            opts_template = {
                "cdp_endpoint": cdp,
                "keep_browser_open": False,
                "auto_click_cta": bool(auto_cta_var.get()),
                "samples": max(1, min(6, int(samples_var.get() or 3))),
                "demo_text": demo_text,
                "llm_provider": provider,
                "llm_api_key": api_key,
                "vision_model": vision_model,
            }

        # CDP 探测：没启动就自动启
        if not self._is_cdp_ready_sync(cdp):
            if not find_chromium_executable():
                messagebox.showerror(
                    "未检测到调试浏览器",
                    f"无法连接 {cdp}，且系统未安装 Chrome/Edge。",
                )
                return
            try:
                port = self._port_from_cdp(cdp)
                proc, exe_used = launch_debug_browser(port=port, headless=False)
                self.browser_proc = proc
                self._append_log(f"已启动调试浏览器: {exe_used} (端口 {port})", "ok")
            except Exception as exc:
                messagebox.showerror("启动失败", str(exc))
                return

        # 保存设置
        self._persist_settings()

        # 清屏、锁按钮、启动 worker
        self._clear_log()
        self._append_log("=" * 60, "ok")
        self._append_log(
            f"批量任务开始: 共 {len(pending)} 个待处理 URL · 操作 = "
            f"{'一键分析' if task == 'analyze' else '视觉指纹训练'}",
            "ok",
        )
        if issues:
            self._append_log(
                f"[文件诊断] {len(issues)} 条问题已跳过：", "warn"
            )
            for it in issues[:10]:
                self._append_log(f"  - {it}", "warn")
        self.status_var.set(f"批量中: 0 / {len(pending)}")
        self.running = True
        self.start_btn.config(state="disabled")
        self.train_btn.config(state="disabled")
        self.batch_btn.config(state="disabled", text="批量中…")
        self.progress["value"] = 0
        self.progress["maximum"] = len(pending)

        self.worker_thread = threading.Thread(
            target=self._run_batch_worker,
            args=(pending, task, opts_template, list_path),
            daemon=True,
        )
        self.worker_thread.start()

    def _batch_pick_file(self, path_var: tk.StringVar, preview_label: ttk.Label) -> None:
        chosen = filedialog.askopenfilename(
            title="选择 URL 清单文件",
            initialdir=str(Path(path_var.get()).parent if path_var.get() else Path.cwd()),
            initialfile="url_list.txt",
            filetypes=[("Text", "*.txt"), ("All", "*.*")],
        )
        if chosen:
            path_var.set(chosen)
            self._batch_refresh_preview(chosen, preview_label)

    def _batch_refresh_preview(self, raw_path: str, preview_label: ttk.Label) -> None:
        try:
            path = Path((raw_path or "").strip())
            if not path:
                preview_label.config(text="（请选择 URL 清单文件）")
                return
            if not path.exists():
                preview_label.config(text=f"文件不存在: {path}")
                return
            rows, issues = self._parse_url_list_file(path)
            pending = sum(1 for _, flag, _ in rows if flag == 0)
            skipped = sum(1 for _, flag, _ in rows if flag == 1)
            lines = [
                f"文件大小: {path.stat().st_size} 字节",
                f"识别行数: 待处理={pending} (flag=0), 已跳过={skipped} (flag=1)",
            ]
            if issues:
                lines.append(
                    f"诊断: {len(issues)} 条问题已跳过（点击下方『开始』会列出前 10 条）"
                )
            preview_label.config(text="\n".join(lines))
        except Exception as exc:
            preview_label.config(text=f"预览失败: {exc}")

    def _run_batch_worker(
        self,
        pending: list[tuple[int, str]],
        task: str,
        opts_template: dict,
        list_path: Path,
    ) -> None:
        """批量 worker：串行处理 pending 里每个 URL。

        登录拦截行为：跟单次模式完全一致——触发就弹横幅、阻塞这一项直到用户登录
        完成或显式点"跳过登录"；用户跳过则该项标记为登录失败、继续下一项。
        """

        log.info(
            "batch worker start: %d items, task=%s, list=%s",
            len(pending), task, list_path,
        )
        loop = asyncio.new_event_loop()
        self.worker_loop = loop
        asyncio.set_event_loop(loop)

        async_handler = get_async_exception_handler()
        if async_handler:
            loop.set_exception_handler(async_handler)

        started_at = time.time()

        async def _run_all() -> list[dict]:
            results: list[dict] = []
            total = len(pending)
            for index, (line_idx, url) in enumerate(pending, start=1):
                item_started_at = time.time()
                self.event_queue.put((
                    "__batch_item_start__",
                    {"index": index, "total": total, "url": url, "task": task},
                ))
                ok = False
                err: Optional[str] = None
                saved_path: Optional[str] = None
                reason: Optional[str] = None
                try:
                    if task == "analyze":
                        opts = RunOptions(url=url, **opts_template)
                        result = await run_scrape(
                            opts,
                            on_event=self._post_event,
                            login_resolver=self._gui_login_resolver,
                        )
                        try:
                            saved_path = self._save_result_to_default(result)
                        except Exception:
                            log.exception("批量分析自动保存失败: url=%s", url)
                        ok = True
                    else:  # train
                        topts = TrainOptions(url=url, **opts_template)
                        tres = await run_train_vision(
                            topts,
                            on_event=self._post_event,
                            login_resolver=self._gui_login_resolver,
                        )
                        ok = bool(tres.get("ok"))
                        if not ok:
                            reason = str(tres.get("reason") or "train_failed")
                            # detail（如果 runner 给了）比 reason 更具诊断价值
                            err = str(tres.get("detail") or reason)
                except Exception as exc:
                    log.exception("batch item %d crashed: url=%s", index, url)
                    err = f"{type(exc).__name__}: {exc}"

                results.append({
                    "index": index,
                    "url": url,
                    "ok": ok,
                    "err": err,
                    "reason": reason,
                    "saved_path": saved_path,
                    "source_line": line_idx + 1,  # 1-based 行号方便用户对照 url_list.txt
                    "elapsed_seconds": round(time.time() - item_started_at, 2),
                })
                self.event_queue.put((
                    "__batch_item_done__",
                    {
                        "index": index, "total": total, "url": url,
                        "ok": ok, "err": err, "saved_path": saved_path,
                    },
                ))
            return results

        try:
            results = loop.run_until_complete(_run_all())
            # 写一份独立的批量报告 JSON（不修改 url_list.txt）
            report_path: Optional[str] = None
            try:
                report_path = self._write_batch_report(
                    results=results,
                    task=task,
                    list_path=list_path,
                    started_at=started_at,
                    finished_at=time.time(),
                )
            except Exception:
                log.exception("写批量报告 JSON 失败")
            self.event_queue.put((
                "__batch_final__",
                {
                    "count": len(pending),
                    "results": results,
                    "task": task,
                    "report_path": report_path,
                    "list_path": str(list_path),
                },
            ))
        except Exception as exc:
            log.exception("batch worker crashed")
            self.event_queue.put(("error", {"message": f"批量异常: {exc}（详见日志）"}))
            self.event_queue.put((
                "__batch_final__",
                {"count": len(pending), "results": [], "task": task},
            ))
        finally:
            try:
                loop.close()
            except Exception:
                log.exception("关闭批量 worker loop 失败")
            log.info("batch worker thread exit")

    def _write_batch_report(
        self,
        *,
        results: list[dict],
        task: str,
        list_path: Path,
        started_at: float,
        finished_at: float,
    ) -> Optional[str]:
        """把批量任务的完整结果写到 ``output/batch_report_<时间戳>.json``。

        故意**不**修改 ``url_list.txt``——清单是用户的输入，不应被工具默默改写。
        如果用户想"下次别再跑同一批"，自己手动调整清单即可。
        """

        output_dir = Path("output")
        output_dir.mkdir(exist_ok=True)
        ts_label = time.strftime("%Y%m%d_%H%M%S", time.localtime(finished_at))
        path = output_dir / f"batch_report_{ts_label}.json"

        ok_count = sum(1 for r in results if r.get("ok"))
        fail_count = len(results) - ok_count

        report = {
            "task": task,
            "url_list_file": str(list_path),
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(started_at)),
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(finished_at)),
            "elapsed_seconds": round(finished_at - started_at, 2),
            "summary": {
                "total": len(results),
                "ok": ok_count,
                "failed": fail_count,
            },
            "items": results,
        }
        with path.open("w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        log.info("批量报告已写入: %s", path)
        return str(path.resolve())

    def _run_train_worker(self, opts: TrainOptions) -> None:
        log.info("train worker thread start: opts=%s", opts)
        loop = asyncio.new_event_loop()
        self.worker_loop = loop
        asyncio.set_event_loop(loop)

        async_handler = get_async_exception_handler()
        if async_handler:
            loop.set_exception_handler(async_handler)

        try:
            # 训练前如果触发登录拦截，会通过 _gui_login_resolver 弹横幅等用户登录
            # （不再硬跑——没登录的训练会把指纹训歪）
            result = loop.run_until_complete(
                run_train_vision(
                    opts,
                    on_event=self._post_event,
                    login_resolver=self._gui_login_resolver,
                )
            )
            log.info("train worker done, ok=%s", result.get("ok"))
            self.event_queue.put(("__train_final__", result))
        except Exception as exc:
            log.exception("train worker crashed")
            self.event_queue.put(("error", {"message": f"训练异常: {exc}（详见日志）"}))
            self.event_queue.put(("__train_final__", {"ok": False, "reason": str(exc)}))
        finally:
            try:
                loop.close()
            except Exception:
                log.exception("关闭 train worker loop 失败")
            log.info("train worker thread exit")

    def on_save(self) -> None:
        """『另存为...』按钮：弹文件选择对话框保存到用户指定路径。"""

        if not self.last_result:
            messagebox.showwarning("提示", "暂无结果可保存。")
            return
        host = urlparse(self.last_result.get("start_url", "")).netloc.replace(":", "_") or "site"
        default_name = f"{host}_{time.strftime('%Y%m%d_%H%M%S')}.json"
        path = filedialog.asksaveasfilename(
            title="保存结果 JSON",
            defaultextension=".json",
            initialfile=default_name,
            filetypes=[("JSON", "*.json"), ("All", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self.last_result, f, ensure_ascii=False, indent=2)
            messagebox.showinfo("已保存", f"结果已写入:\n{path}")
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc))

    def _save_result_to_default(self, result: Optional[dict] = None) -> Optional[str]:
        """把指定结果（默认 ``self.last_result``）自动写到 ``output/<host>_<ts>.json``。

        - 文件名跟 CLI 风格一致：host + 时间戳（同一目标多次跑不会互相覆盖）
        - 失败抛异常，由调用方记 log；成功返回绝对路径字符串
        - output 目录不存在会自动创建
        - 批量模式可显式传 result 进来，避免跟主线程的 self.last_result 共享状态
        """

        target = result if result is not None else self.last_result
        if not target:
            return None
        output_dir = Path("output")
        output_dir.mkdir(exist_ok=True)
        host = (
            urlparse(target.get("start_url", "")).netloc.replace(":", "_")
            or "site"
        )
        fname = f"{host}_{time.strftime('%Y%m%d_%H%M%S')}.json"
        path = output_dir / fname
        with path.open("w", encoding="utf-8") as f:
            json.dump(target, f, ensure_ascii=False, indent=2)
        return str(path.resolve())

    # ---------- 批量操作：url_list.txt 解析与回写 ----------

    # 两字段分隔符：任意空白 / 制表 / 逗号 / 竖线
    _URL_LIST_SEP = re.compile(r"[\s,|]+")

    @staticmethod
    def _parse_url_list_file(path: Path) -> tuple[list[tuple[int, int, str]], list[str]]:
        """读 ``url_list.txt``。

        每行格式形如 ``<flag> <url>``，第一字段是 ``0`` 或 ``1``（标记是否已处理），
        第二字段是 URL。分隔符任意空白 / 制表 / 逗号 / 竖线。``#`` 开头的行视为注释跳过，
        空行跳过。flag 解析失败的行也跳过并在 issues 里记录。

        返回 ``(rows, issues)``：
        - rows: ``[(line_idx_0based, flag, url), ...]`` 全部有效行（含 flag=1 的已处理行）
        - issues: 人类可读的诊断信息列表（用于在 GUI 上提示）
        """

        if not path.exists():
            return [], [f"文件不存在: {path}"]

        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            return [], [f"读取 {path} 失败: {exc}"]

        rows: list[tuple[int, int, str]] = []
        issues: list[str] = []
        for lineno0, raw in enumerate(text.splitlines()):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = App._URL_LIST_SEP.split(line, maxsplit=1)
            if len(parts) != 2:
                issues.append(f"第 {lineno0 + 1} 行格式不对（缺少 URL 字段）: {raw!r}")
                continue
            flag_str, url = parts[0].strip(), parts[1].strip()
            try:
                flag = int(flag_str)
            except ValueError:
                issues.append(
                    f"第 {lineno0 + 1} 行 flag 不是整数（应为 0/1）: {flag_str!r}"
                )
                continue
            if flag not in (0, 1):
                issues.append(
                    f"第 {lineno0 + 1} 行 flag={flag} 既不是 0 也不是 1，已跳过"
                )
                continue
            if not url:
                issues.append(f"第 {lineno0 + 1} 行 URL 为空")
                continue
            rows.append((lineno0, flag, url))
        return rows, issues

    # 注意：之前这里有一个 _mark_url_list_done 方法用于"成功后把 flag 从 0 改 1"，
    # 已经按用户要求移除——url_list.txt 是用户的输入清单，工具不会写它。
    # 所有运行结果都落在独立的 output/batch_report_<时间戳>.json。

    def on_quit(self) -> None:
        if self.running:
            if not messagebox.askyesno("退出确认", "正在爬取中，是否仍要退出？"):
                return
        log.info("on_quit: 用户退出 GUI (running=%s)", self.running)
        # 退出前再保存一次，把刚填的但还没点"开始爬取"的内容也存下来
        self._persist_settings()
        # 调试浏览器是用 DETACHED_PROCESS 启动的，不会跟着 GUI 退出。
        # 这里在日志里提示一下，方便用户找到那个 pid 决定是否手动关闭。
        if self.browser_proc is not None and self.browser_proc.poll() is None:
            log.info(
                "退出 GUI 时调试浏览器仍在运行 pid=%s（不会自动关闭，可以继续看抓完的页面，"
                "若不再需要请手动关闭浏览器窗口或结束进程）",
                self.browser_proc.pid,
            )
        try:
            self.root.destroy()
        except Exception:
            log.exception("destroy root 时异常")

    def on_reset_settings(self) -> None:
        """删除本地 settings.json，并把当前 UI 重置为默认值。"""

        path = settings_path()
        if not messagebox.askyesno(
            "重置配置确认",
            f"将删除配置文件：\n{path}\n\n"
            "已保存的 API Key、URL、CDP 等会全部被清空。确定继续？",
        ):
            return
        try:
            if path.exists():
                path.unlink()
                log.info("已删除 settings 文件: %s", path)
        except Exception:
            log.exception("删除 settings 文件失败")
            messagebox.showerror("重置失败", "删除配置文件失败，详情见日志。")
            return

        defaults = GuiSettings()
        self.settings = defaults
        self._last_provider = defaults.llm_provider
        self.url_var.set(defaults.url)
        self.cdp_var.set(defaults.cdp_endpoint)
        self.max_pages_var.set(defaults.max_pages)
        self.llm_provider_var.set(defaults.llm_provider)
        self.llm_key_var.set("")
        self.try_demo_var.set(defaults.try_demo)
        self.demo_text_var.set(defaults.demo_text)
        self.use_vision_var.set(defaults.use_vision_locator)
        self.vision_model_var.set(defaults.vision_model)
        self._append_log("配置已重置为默认值。", "ok")

    def on_open_log(self) -> None:
        """用资源管理器打开日志文件夹，并选中 gui.log。"""

        path = get_log_path()
        log.info("on_open_log: %s", path)
        try:
            if os.name == "nt":
                # /select, 让资源管理器高亮指定文件
                subprocess.Popen(["explorer", "/select,", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(get_log_dir())])
        except Exception:
            log.exception("打开日志失败")
            messagebox.showinfo("日志位置", f"日志文件位于:\n{path}")

    def _on_tk_exception(self, exc, val, tb) -> None:
        """tkinter 回调里抛的异常都走这里。默认行为是打印到 stderr，这里改为进日志 + 弹窗。"""

        log.critical(
            "tk callback 异常: %s\n%s", val, "".join(traceback.format_exception(exc, val, tb))
        )
        try:
            messagebox.showerror(
                "界面异常",
                f"出现了一个内部错误：\n{val}\n\n详情已写入日志文件，可点击 [打开日志文件] 查看。",
            )
        except Exception:
            pass

    def _on_login_done(self) -> None:
        """用户在 GUI 上点了"我已登录"或"跳过"。"""

        self._append_log("用户确认登录完成（或选择跳过），继续抓取…", "ok")
        self.login_banner.pack_forget()
        self.login_ack_event.set()

    # ---------- 后台线程 ----------

    async def _gui_login_resolver(self, ctx: dict) -> None:
        """GUI 模式的登录 resolver。

        在 GUI 上显示醒目横幅，阻塞 worker 线程直到用户点了"我已完成登录"/
        "跳过登录" 按钮或超时。所有 worker（单次爬取、训练、批量）都用这一个，
        保证三种入口下"触发登录就停下来等"的行为完全一致。
        """

        log.info("login_resolver invoked: %s", ctx)
        self.event_queue.put(("__login_show__", ctx))
        self.login_ack_event.clear()
        timeout = float(ctx.get("timeout_seconds") or 600)
        self.login_ack_event.wait(timeout=timeout)
        log.info("login_resolver continued: url=%s", ctx.get("url"))
        self.event_queue.put(("__login_hide__", {}))

    def _run_worker(self, opts: RunOptions) -> None:
        log.info("worker thread start: opts=%s", opts)
        loop = asyncio.new_event_loop()
        self.worker_loop = loop
        asyncio.set_event_loop(loop)

        # 把全局 asyncio handler 接到这个 loop 上，捕获未处理协程异常
        async_handler = get_async_exception_handler()
        if async_handler:
            loop.set_exception_handler(async_handler)

        try:
            final = loop.run_until_complete(
                run_scrape(opts, on_event=self._post_event, login_resolver=self._gui_login_resolver)
            )
            log.info(
                "worker thread done, result_source=%s visited=%d login_events=%d",
                final.get("result_source"),
                len(final.get("visited_pages") or []),
                len(final.get("login_encounters") or []),
            )
            self.event_queue.put(("__final__", final))
        except Exception as exc:
            log.exception("worker thread crashed")
            self.event_queue.put(("error", {"message": f"运行异常: {exc}（详见日志文件）"}))
            self.event_queue.put(("__final__", None))
        finally:
            try:
                loop.close()
            except Exception:
                log.exception("关闭 worker event loop 失败")
            log.info("worker thread exit")

    def _post_event(self, kind: str, payload: dict) -> None:
        """后台线程把事件放进队列，主线程消费。"""

        self.event_queue.put((kind, payload))

    def _on_train_done(self, result: dict) -> None:
        """训练流程结束（成功或失败）后的 UI 收尾，主线程调用。"""

        self.running = False
        self.start_btn.config(state="normal")
        self.train_btn.config(state="normal", text="训练视觉指纹（高精度）")
        self.progress["value"] = 0

        ok = bool(result.get("ok"))
        stats = result.get("stats") or {}
        plan = result.get("plan") or {}

        if ok:
            self.status_var.set("训练完成 · 指纹已写入 vision_cache.json")
            self._append_log("=" * 60, "ok")
            self._append_log(
                f"[train] 训练完成 · 缓存文件: {result.get('cache_file')}", "ok"
            )
            try:
                self._show_train_result_dialog(stats, plan, cache_file=result.get("cache_file"))
            except Exception:
                log.exception("显示训练结果对话框失败")
        else:
            self.status_var.set("训练失败 · 请查看日志")
            self._append_log("=" * 60, "err")
            self._append_log(
                f"[train] 训练失败: {result.get('reason')}", "err"
            )
            try:
                messagebox.showerror(
                    "训练失败",
                    f"训练未成功：{result.get('reason')}\n\n"
                    f"成功采样数: {stats.get('samples_succeeded', 0)}/{stats.get('samples_requested', 0)}\n"
                    "详情请见日志窗口。",
                )
            except Exception:
                log.exception("显示训练失败对话框失败")

    def _on_batch_done(self, payload: dict) -> None:
        """批量流程结束后的 UI 收尾 + 弹结果总结对话框。"""

        self.running = False
        self.start_btn.config(state="normal")
        self.train_btn.config(state="normal")
        self.batch_btn.config(state="normal", text="批量操作...")
        self.progress["value"] = 0

        results = payload.get("results") or []
        task = payload.get("task")
        report_path = payload.get("report_path")
        ok_count = sum(1 for r in results if r.get("ok"))
        fail_count = len(results) - ok_count

        self._append_log("=" * 60, "ok")
        self._append_log(
            f"[batch] 批量任务结束 · 操作={task} · 成功 {ok_count} / 失败 {fail_count} / 总数 {len(results)}",
            "ok" if fail_count == 0 else "warn",
        )
        if report_path:
            self._append_log(f"[batch] 报告已写入: {report_path}", "ok")
        self.status_var.set(
            f"批量完成 · 成功 {ok_count} / 失败 {fail_count} / 总数 {len(results)}"
            + (f" · 报告: {report_path}" if report_path else "")
        )
        # 弹个简单结果对话框
        try:
            self._show_batch_result_dialog(
                results, task, report_path=report_path, list_path=payload.get("list_path")
            )
        except Exception:
            log.exception("显示批量结果对话框失败")

    def _show_batch_result_dialog(
        self,
        results: list[dict],
        task: Optional[str],
        report_path: Optional[str] = None,
        list_path: Optional[str] = None,
    ) -> None:
        if not results:
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("批量任务结果")
        dlg.geometry("780x520")
        dlg.transient(self.root)

        head = ttk.Frame(dlg, padding=12)
        head.pack(fill=tk.X)
        ok_count = sum(1 for r in results if r.get("ok"))
        fail_count = len(results) - ok_count

        head_lines = [
            f"操作类型: {'一键结构化分析' if task == 'analyze' else '视觉指纹训练'}",
            f"总数: {len(results)} · 成功: {ok_count} · 失败: {fail_count}",
        ]
        if list_path:
            head_lines.append(f"输入清单: {list_path}  (本工具不会修改此文件)")
        if report_path:
            head_lines.append(f"运行结果报告: {report_path}")
        ttk.Label(
            head,
            text="\n".join(head_lines),
            font=("Microsoft YaHei", 10),
            justify="left",
            anchor="w",
        ).pack(fill=tk.X, anchor="w")

        cols = ("idx", "status", "url", "detail")
        tree = ttk.Treeview(dlg, columns=cols, show="headings", height=14)
        tree.heading("idx", text="#")
        tree.heading("status", text="结果")
        tree.heading("url", text="URL")
        tree.heading("detail", text="保存路径 / 错误原因")
        tree.column("idx", width=40, anchor="center", stretch=False)
        tree.column("status", width=60, anchor="center", stretch=False)
        tree.column("url", width=240, anchor="w", stretch=True)
        tree.column("detail", width=380, anchor="w", stretch=True)
        for i, r in enumerate(results, start=1):
            if r.get("ok"):
                status = "✓ 成功"
                detail = r.get("saved_path") or ""
            elif r.get("reason") == "login_required" or r.get("reason") == "login_required_after_cta":
                status = "⚠ 未登录"
                detail = r.get("err") or "用户未在登录提示中完成登录，已跳过该项"
            else:
                status = "✗ 失败"
                detail = r.get("err") or r.get("reason") or ""
            tree.insert("", tk.END, values=(i, status, r.get("url"), detail))
        sb = ttk.Scrollbar(dlg, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(12, 0), pady=(4, 12))
        sb.pack(side=tk.RIGHT, fill=tk.Y, padx=(0, 12), pady=(4, 12))

    def _show_train_result_dialog(self, stats: dict, plan: dict, cache_file: Optional[str]) -> None:
        """成功后弹一个非阻塞窗口展示赢家方案 + key_elements + 每次采样原始结果。"""

        dlg = tk.Toplevel(self.root)
        dlg.title("训练结果 · 视觉指纹")
        dlg.geometry("820x640")
        dlg.transient(self.root)

        def _fp_label(fp: dict) -> str:
            return (
                fp.get("text_eq")
                or fp.get("aria_contains")
                or fp.get("cls_contains")
                or fp.get("note")
                or f"dom_idx={fp.get('dom_idx')}"
            )

        head = ttk.Frame(dlg, padding=12)
        head.pack(fill=tk.X)

        chain = plan.get("submit_chain") or []
        chain_labels = [_fp_label(fp) for fp in chain if isinstance(fp, dict)]

        summary_lines = [
            f"URL: {stats.get('url')}",
            f"视觉模型: {stats.get('model')}",
            f"采样: 成功 {stats.get('samples_succeeded')} / 请求 {stats.get('samples_requested')}",
            "",
            f"【提交按钮链】dom_idx={stats.get('winner_chain_dom_idx')}",
            f"  标签: {chain_labels}",
            f"  赢家票数: {stats.get('winner_votes')}/{stats.get('samples_succeeded')}  "
            f"置信度: {stats.get('confidence')}",
            "",
            f"缓存文件: {cache_file}",
        ]
        ttk.Label(
            head,
            text="\n".join(summary_lines),
            justify="left",
            anchor="w",
            font=("Microsoft YaHei", 10),
        ).pack(fill=tk.X, anchor="w")

        # key_elements 用 Treeview 表格展示
        ke_plan = plan.get("key_elements") or {}
        ke_stats = stats.get("key_elements") or {}
        if ke_plan or ke_stats:
            ke_frame = ttk.LabelFrame(dlg, text="关键元素（按角色分类，每个角色独立投票）", padding=6)
            ke_frame.pack(fill=tk.BOTH, expand=False, padx=12, pady=(4, 4))

            cols = ("role", "labels", "dom_idx", "votes", "from_sample")
            tree = ttk.Treeview(ke_frame, columns=cols, show="headings", height=8)
            tree.heading("role", text="角色")
            tree.heading("labels", text="按钮标签")
            tree.heading("dom_idx", text="dom_idx")
            tree.heading("votes", text="票数/采样")
            tree.heading("from_sample", text="来源采样")
            tree.column("role", width=90, anchor="w", stretch=False)
            tree.column("labels", width=260, anchor="w", stretch=True)
            tree.column("dom_idx", width=90, anchor="w", stretch=False)
            tree.column("votes", width=80, anchor="center", stretch=False)
            tree.column("from_sample", width=80, anchor="center", stretch=False)

            for role, fps in ke_plan.items():
                fp_labels = [_fp_label(fp) for fp in fps if isinstance(fp, dict)]
                fp_dom = [fp.get("dom_idx") for fp in fps if isinstance(fp, dict)]
                st = ke_stats.get(role) or {}
                votes_text = f"{st.get('votes', '?')}/{st.get('samples', '?')}"
                from_sample = st.get("from_sample_index", "-")
                tree.insert(
                    "", tk.END,
                    values=(role, ", ".join(fp_labels), ",".join(str(x) for x in fp_dom),
                            votes_text, from_sample),
                )
            # 同时把"被多数否决/丢弃"的角色也列出来（如果有），帮用户理解
            for role, st in ke_stats.items():
                if role in ke_plan:
                    continue
                decision = st.get("decision", "")
                if decision and decision != "accepted":
                    tree.insert(
                        "", tk.END,
                        values=(role, f"(未采纳: {decision})", "",
                                f"{st.get('votes','?')}/{st.get('samples','?')}", "-"),
                    )

            sb = ttk.Scrollbar(ke_frame, orient="vertical", command=tree.yview)
            tree.configure(yscrollcommand=sb.set)
            tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            sb.pack(side=tk.RIGHT, fill=tk.Y)

        ttk.Label(
            dlg,
            text="完整 JSON（plan + 每次采样原始结果）：",
            padding=(12, 6, 12, 0),
            anchor="w",
        ).pack(fill=tk.X)

        body = scrolledtext.ScrolledText(dlg, wrap=tk.WORD, font=("Consolas", 9), height=12)
        body.pack(fill=tk.BOTH, expand=True, padx=12, pady=(2, 8))
        body.insert(
            "1.0",
            json.dumps(
                {"plan": plan, "stats": stats},
                ensure_ascii=False,
                indent=2,
            ),
        )
        body.configure(state="disabled")

        ttk.Button(dlg, text="关闭", command=dlg.destroy).pack(pady=(0, 12))

    # ---------- 主线程：事件循环 ----------

    def _poll_events(self) -> None:
        try:
            while True:
                try:
                    kind, payload = self.event_queue.get_nowait()
                except queue.Empty:
                    break
                self._handle_event(kind, payload)
        finally:
            self.root.after(80, self._poll_events)

    def _handle_event(self, kind: str, payload: dict) -> None:
        if kind == "__final__":
            self.running = False
            self.start_btn.config(state="normal", text="🚀 一键结构化分析")
            if payload:
                self.last_result = payload
                self.save_btn.config(state="normal")
                visited_count = len(payload.get("visited_pages") or [])
                self._append_log("=" * 50, "ok")
                self._append_log("[OK] 爬取流程结束。", "ok")
                login_events = payload.get("login_encounters") or []
                if login_events:
                    self._append_log(
                        f"本次共触发登录拦截 {len(login_events)} 次。", "warn"
                    )

                # 一键模式：自动把 JSON 落盘到 output/，并把状态栏直接指向那个文件
                saved_path: Optional[str] = None
                if self._auto_save_after_run:
                    self._auto_save_after_run = False
                    try:
                        saved_path = self._save_result_to_default()
                    except Exception:
                        log.exception("自动保存结果失败")
                        self._append_log(
                            "[warn] 自动保存结果失败，请点『另存为...』手动保存（详情见日志）", "warn"
                        )

                if saved_path:
                    self._append_log(f"📁 结果已自动保存: {saved_path}", "ok")
                    self.status_var.set(
                        f"完成 · 已访问 {visited_count} 页 · 已保存: {saved_path}"
                    )
                    self._append_log(
                        "想存到其它位置可以点『另存为...』再选一个路径保存。", "info"
                    )
                else:
                    self.status_var.set(f"完成 · 已写入 {visited_count} 页")
                    self._append_log("点击右上方『另存为...』按钮可保存完整 JSON。", "info")
            else:
                # 失败也要重置自动保存标志，避免下一次误触发
                self._auto_save_after_run = False
                self.status_var.set("失败 · 请查看日志")
                self._append_log("[ERR] 爬取异常结束。", "err")
            return

        if kind == "__train_final__":
            self._on_train_done(payload or {})
            return

        if kind == "__batch_item_start__":
            idx = payload.get("index")
            total = payload.get("total")
            task = payload.get("task")
            self._append_log("=" * 60, "info")
            self._append_log(
                f"[batch {idx}/{total}] 开始处理 ({task}): {payload.get('url')}",
                "info",
            )
            self.status_var.set(f"批量中: {idx}/{total} · {payload.get('url')}")
            return
        if kind == "__batch_item_done__":
            idx = payload.get("index")
            total = payload.get("total")
            ok = payload.get("ok")
            if ok:
                saved = payload.get("saved_path")
                tail = f"  📁 {saved}" if saved else ""
                self._append_log(
                    f"[batch {idx}/{total}] ✓ 完成: {payload.get('url')}{tail}", "ok"
                )
            else:
                self._append_log(
                    f"[batch {idx}/{total}] ✗ 失败: {payload.get('url')}  err={payload.get('err')}",
                    "err",
                )
            try:
                self.progress["value"] = int(idx or self.progress["value"])
            except Exception:
                pass
            return
        if kind == "__batch_final__":
            self._on_batch_done(payload or {})
            return

        if kind == "__login_show__":
            self._show_login_banner(payload)
            return
        if kind == "__login_hide__":
            self.login_banner.pack_forget()
            return

        if kind == "run_start":
            self._append_log(
                f"-> 启动爬取 {payload.get('url')} (CDP={payload.get('cdp_endpoint')})",
                "info",
            )
        elif kind == "explore_start":
            self._append_log(
                f"-> 探索开始，最多 {payload.get('max_pages')} 个页面", "info"
            )
        elif kind == "visit_page":
            idx = payload.get("index")
            total = payload.get("total")
            self.progress["value"] = idx
            self.progress["maximum"] = total or self.progress["maximum"]
            self._append_log(
                f"[{idx}/{total}] 访问 {payload.get('label', '')} -> {payload.get('url')}",
                "info",
            )
            self.status_var.set(f"访问 {idx}/{total}: {payload.get('url')}")
        elif kind == "page_snapshot":
            self.visited_pages.append(payload.get("url") or "")
            self._append_log(
                f"    标题: {(payload.get('title') or '')[:80]}", "info"
            )
            if payload.get("h1"):
                self._append_log(f"    H1:   {payload['h1'][:80]}", "info")
        elif kind == "section_added":
            anchors = payload.get("anchors") or []
            self._append_log(
                f"    + 切出 {payload.get('count')} 个 section: {', '.join(anchors[:6])}",
                "info",
            )
        elif kind == "cta_attempt":
            jumped = payload.get("jumped_to")
            text = payload.get("text")
            if jumped:
                self._append_log(f"    [CTA] 点击 {text!r}, 跳转 -> {jumped}", "info")
            elif payload.get("no_jump"):
                self._append_log(f"    [CTA] 点击 {text!r} 但未跳转（可能弹了浮层）", "warn")
            else:
                self._append_log(f"    [CTA] 尝试点击主 CTA: {text!r}", "info")
        elif kind == "login_required":
            url = payload.get("url")
            reasons = payload.get("reasons") or []
            self._append_log("    ⚠ 触发登录拦截", "login")
            self._append_log(f"        URL: {url}", "warn")
            for r in reasons:
                self._append_log(f"        · {r}", "warn")
        elif kind == "login_resolved":
            self._append_log("    ✓ 登录暂停结束，继续抓取", "ok")
        elif kind == "new_candidates":
            self._append_log(
                f"    新增候选 {payload.get('count')} 个: {payload.get('top')}", "info"
            )
        elif kind == "explore_done":
            self._append_log(
                f"-> 探索结束，共收集 {payload.get('snapshots_count')} 个快照", "ok"
            )
        elif kind == "data_update":
            data = payload.get("data") or {}
            source = payload.get("source")
            self.current_data = data
            self._refresh_fields_tree(data, source=source)
        elif kind == "llm_start":
            self.status_var.set(f"调用 LLM ({payload.get('model')})…")
            self._append_log(
                f"-> 调用 LLM: {payload.get('model')} @ {payload.get('base_url')}",
                "info",
            )
        elif kind == "llm_done":
            self._append_log(f"-> LLM 整合完成 ({payload.get('model')})", "ok")
        elif kind == "demo_enabled":
            self._append_log(
                "[demo] 已开启『试用主功能』：找到输入框后将自动输入并提交（会消耗账号积分/费用）",
                "warn",
            )
            self._append_log(f"        试用输入: {payload.get('text', '')!r}", "warn")
        elif kind == "demo_start":
            self._append_log(f"    [demo] 准备在 {payload.get('url')} 试用主功能…", "info")
        elif kind == "demo_input":
            self._append_log(f"    [demo] 已写入输入框: {payload.get('text', '')!r}", "info")
        elif kind == "demo_submit":
            pass_idx = payload.get("pass")
            matched = payload.get("matched") or ""
            self._append_log(
                f"    [demo] 点击提交按钮 (step={pass_idx}): {payload.get('text', '')!r}"
                f"  via={matched}",
                "info",
            )
        elif kind == "vision_enabled":
            self._append_log(
                f"[vision] 已开启视觉模型识别提交按钮: model={payload.get('model')} "
                f"base_url={payload.get('base_url')}",
                "info",
            )
        elif kind == "vision_cache_hit":
            self._append_log(
                f"    [vision] 命中本地缓存: 按钮链 {payload.get('chain_size')} 步 "
                f"(model={payload.get('vision_model')}, 录制于 {payload.get('updated_at')})",
                "ok",
            )
        elif kind == "vision_start":
            self._append_log(
                f"    [vision] 调用视觉模型识别提交按钮: {payload.get('model')}",
                "info",
            )
        elif kind == "vision_result":
            reason = (payload.get("reason") or "")[:100]
            ids = payload.get("submit_chain_ids")
            self._append_log(
                f"    [vision] 模型给出按钮链 ids={ids}; 理由: {reason}",
                "info",
            )
        elif kind == "train_run_start":
            self._append_log(
                f"[train] 启动训练: url={payload.get('url')} "
                f"samples={payload.get('samples')} model={payload.get('model')} "
                f"auto_click_cta={payload.get('auto_click_cta')}",
                "info",
            )
        elif kind == "train_cta_attempt":
            self._append_log(
                f"[train] 训练前尝试点击主 CTA: {payload.get('url')}", "info"
            )
        elif kind == "train_cta_done":
            self._append_log(
                f"[train] CTA 跳转完成，将在 {payload.get('url')} 上训练", "ok"
            )
        elif kind == "train_start":
            self._append_log(
                f"[train] 在 {payload.get('url')} 训练 {payload.get('samples')} 次采样 "
                f"(滚动模式: {payload.get('scroll_modes')})",
                "info",
            )
        elif kind == "train_sample_start":
            idx = payload.get("index")
            total = payload.get("total")
            scroll = payload.get("scroll")
            self._append_log(
                f"  [train {idx}/{total}] 采样 (scroll={scroll})…", "info"
            )
            try:
                self.progress["value"] = max(0, (int(idx or 1) - 1))
            except Exception:
                pass
            self.status_var.set(f"训练采样 {idx}/{total} (scroll={scroll})…")
        elif kind == "train_sample_done":
            idx = payload.get("index")
            if payload.get("ok"):
                chain = payload.get("chain_dom_idx") or []
                labels = payload.get("chain_labels") or []
                self._append_log(
                    f"  [train {idx}] ✓ chain_dom={chain} labels={labels} "
                    f"input={payload.get('input_id')} reason={(payload.get('reason') or '')[:80]}",
                    "ok",
                )
            else:
                self._append_log(
                    f"  [train {idx}] ✗ 跳过: {payload.get('error')}", "warn"
                )
            try:
                self.progress["value"] = int(idx or self.progress["value"])
            except Exception:
                pass
        elif kind == "train_done":
            self._append_log(
                f"[train] ✓ 训练成功: 按钮链 {payload.get('chain_size')} 步, "
                f"samples={payload.get('samples')}, confidence={payload.get('confidence')}",
                "ok",
            )
            self._append_log(
                f"        winner_chain_dom_idx={payload.get('winner_chain_dom_idx')} "
                f"labels={payload.get('labels')}",
                "ok",
            )
            ke = payload.get("key_elements") or {}
            if ke:
                self._append_log(
                    f"        额外识别到 {len(ke)} 个关键元素角色:", "ok"
                )
                for role, labels in ke.items():
                    self._append_log(f"          · {role}: {labels}", "ok")
        elif kind == "train_failed":
            self._append_log(
                f"[train] ✗ 训练失败: {payload.get('reason')}", "err"
            )
        elif kind == "demo_done":
            preview = payload.get("output_preview") or ""
            self._append_log(f"    [demo] 拿到输出（前 200 字）：{preview}", "ok")
        elif kind == "demo_no_output":
            self._append_log(
                f"    [demo] 提交后 {payload.get('waited')}s 内未检测到明显输出，跳过", "warn"
            )
        elif kind == "demo_skipped":
            self._append_log(
                f"    [demo] 跳过试用: {payload.get('reason')}", "warn"
            )
        elif kind == "warn":
            self._append_log(f"[warn] {payload.get('message')}", "warn")
        elif kind == "error":
            self._append_log(f"[ERR] {payload.get('message')}", "err")
        elif kind == "run_done":
            self._append_log(
                f"-> 流程完成 (source={payload.get('result_source')}, "
                f"snapshots={payload.get('snapshots')})",
                "ok",
            )

    # ---------- 视图刷新 ----------

    def _show_login_banner(self, ctx: dict) -> None:
        url = ctx.get("url") or "(unknown)"
        reasons = ctx.get("reasons") or []
        reason_str = "；".join(reasons) if reasons else "（无具体证据，可能是兜底）"
        self.login_msg_var.set(
            "⚠ 检测到当前页面需要登录！\n\n"
            f"页面: {url}\n"
            f"原因: {reason_str}\n\n"
            "请在已打开的 Chrome 调试窗口中完成登录，登录完成后点击右侧按钮继续抓取。"
        )
        self.login_banner.pack(fill=tk.X, padx=10, pady=(0, 10))
        self.last_login_url = url

    def _refresh_fields_tree(self, data: dict, source: Optional[str] = None) -> None:
        for key, _label in DISPLAY_FIELDS:
            v = data.get(key)
            display = _fmt_value(v)
            if len(display) > 120:
                display = display[:117] + "…"
            label_text = self.fields_tree.set(key, "field")
            if source and source.startswith("llm"):
                if "(LLM)" not in label_text:
                    label_text = label_text + "  (LLM)"
            else:
                label_text = label_text.replace("  (LLM)", "")
            self.fields_tree.item(key, values=(label_text, display))

    def _append_log(self, text: str, tag: str = "info") -> None:
        self.log_widget.insert(tk.END, text + "\n", tag)
        self.log_widget.see(tk.END)

    def _clear_log(self) -> None:
        self.log_widget.delete("1.0", tk.END)


def main() -> None:
    # 第一时间初始化日志，确保后续任何崩溃都能被记录
    setup_logging()
    log.info("启动 StructAIWeb GUI")
    try:
        root = tk.Tk()
        App(root)
        root.mainloop()
    except Exception:
        log.exception("GUI 主循环抛出未捕获异常")
        raise
    log.info("StructAIWeb GUI 正常退出")


if __name__ == "__main__":
    main()
