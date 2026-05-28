"""StructAIWeb 爬虫 CLI 入口。

用法（PowerShell / CMD）::

    # 1) 先用 start_chrome.bat 启动带调试端口的 Chrome
    # 2) 然后执行：
    python -m scraper.main https://laughchat.cn/home

输出会写入 ``./output/<host>_<timestamp>.json``。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import yaml


def _force_utf8_stdout() -> None:
    """Windows 控制台默认 GBK，会把中文 print 弄成乱码。强制 stdout/stderr 用 UTF-8。"""

    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_force_utf8_stdout()

from .runner import LLM_PRESETS, RunOptions, run_scrape


DEFAULT_CONFIG: dict = {
    "browser": {"cdp_endpoint": "http://127.0.0.1:9222"},
    "crawl": {
        "max_pages": 12,
        "page_wait_ms": 2500,
        "open_new_tab": True,
        "same_site_only": True,
    },
    "llm": {
        "provider": "none",
        "base_url": "",
        "model": "",
        "api_key": "",
        "presets": LLM_PRESETS,
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    """递归合并两个 dict，override 优先。"""

    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: Optional[Path]) -> dict:
    if not path:
        return DEFAULT_CONFIG
    if not path.exists():
        print(f"[!] 未找到配置文件 {path}，使用内置默认配置。")
        return DEFAULT_CONFIG
    with path.open("r", encoding="utf-8") as f:
        user_cfg = yaml.safe_load(f) or {}
    return _deep_merge(DEFAULT_CONFIG, user_cfg)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="爬取 AI SaaS 应用的基础信息（Playwright + CDP）。"
    )
    parser.add_argument("url", help="目标 SaaS 的起始 URL，例如 https://laughchat.cn/home")
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=Path("config.yaml"),
        help="YAML 配置文件路径（默认 ./config.yaml，没有则使用内置默认值）",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="输出 JSON 文件路径（默认 ./output/<host>_<timestamp>.json）",
    )
    parser.add_argument("--max-pages", type=int, default=None, help="覆盖配置中的 max_pages。")
    parser.add_argument("--cdp", default=None, help="覆盖 CDP endpoint")
    parser.add_argument(
        "--llm-provider",
        default=None,
        help="覆盖 LLM provider：none/openai/dashscope/deepseek/custom",
    )
    parser.add_argument("--llm-api-key", default=None, help="覆盖 LLM api key")
    parser.add_argument(
        "--no-new-tab", action="store_true", help="不开新标签页，直接复用当前活动 Tab。"
    )
    parser.add_argument(
        "--keep-snapshots",
        action="store_true",
        help="结果 JSON 中同时保留每个抓取页面的快照（调试用，文件会较大）。",
    )
    parser.add_argument(
        "--login-wait-seconds",
        type=float,
        default=300.0,
        help="遇到登录拦截最长等待秒数（默认 300）。",
    )
    # 试用主功能默认开启，仅消耗一次积分，用以评估实际效果。
    demo_group = parser.add_mutually_exclusive_group()
    demo_group.add_argument(
        "--try-features",
        dest="try_features",
        action="store_true",
        default=True,
        help="登录后在主输入框中输入一段文本并点提交（消耗一次积分）。默认开启。",
    )
    demo_group.add_argument(
        "--no-try-features",
        dest="try_features",
        action="store_false",
        help="禁用主功能试用（不会触发任何提交动作）。",
    )
    parser.add_argument(
        "--demo-text",
        default="你好，请用一句话介绍你自己。",
        help="--try-features 启用时用于试用的输入文本。",
    )
    # 视觉模型识别提交按钮（首次访问会调一次多模态 LLM，结果缓存到 ~/.structaiweb/vision_cache.json）
    parser.add_argument(
        "--vision-locator",
        action="store_true",
        help="开启视觉模型识别提交按钮链（需要 --llm-provider/--llm-api-key 至少能访问多模态模型）",
    )
    parser.add_argument(
        "--vision-model",
        default="",
        help="视觉模型名（默认 qwen-vl-max-latest，跑在阿里百炼上；"
             "如改用 OpenAI 可填 gpt-4o；智谱可填 glm-4v）。",
    )
    parser.add_argument(
        "--vision-base-url",
        default="",
        help="视觉模型 base_url，留空时复用 --llm-* 的 base_url。",
    )
    parser.add_argument(
        "--vision-api-key",
        default="",
        help="视觉模型 api key，留空时复用 --llm-api-key。",
    )
    return parser.parse_args()


def _default_output_path(url: str) -> Path:
    host = urlparse(url).netloc.replace(":", "_") or "site"
    ts = time.strftime("%Y%m%d_%H%M%S")
    out_dir = Path("output")
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir / f"{host}_{ts}.json"


def _cli_event_printer(kind: str, payload: dict) -> None:
    """CLI 模式下事件回调的默认实现：发生关键事件时打印简短摘要。

    详细日志仍然由各模块自己的 print 输出（保持原有 CLI 体验）。
    这里只补一些 runner 层级的事件提示。
    """

    if kind == "run_start":
        return  # 启动横幅已经在 cli_run() 自己打了
    if kind == "llm_start":
        print(f"[*] 调用 LLM: {payload.get('model')} @ {payload.get('base_url')}")
    elif kind == "llm_done":
        print(f"[*] LLM 整合完成 ({payload.get('model')})")
    elif kind == "demo_enabled":
        print(f"[!] 已开启试用主功能（消耗积分）: text={payload.get('text')!r}")
    elif kind == "demo_done":
        preview = (payload.get("output_preview") or "")[:200]
        print(f"[*] 试用输出预览: {preview}")
    elif kind == "demo_no_output":
        print(f"[!] 试用 {payload.get('waited')}s 内未检测到明显输出")
    elif kind == "demo_skipped":
        print(f"[!] 试用被跳过: reason={payload.get('reason')}")
    elif kind == "vision_enabled":
        print(f"[*] 视觉识别已启用: model={payload.get('model')} base_url={payload.get('base_url')}")
    elif kind == "vision_cache_hit":
        print(
            f"[*] 视觉缓存命中: 按钮链 {payload.get('chain_size')} 步 "
            f"(model={payload.get('vision_model')}, 录制于 {payload.get('updated_at')})"
        )
    elif kind == "vision_start":
        print(f"[*] 调用视觉模型识别提交按钮: {payload.get('model')}")
    elif kind == "vision_result":
        ids = payload.get("submit_chain_ids")
        print(f"[*] 视觉模型给出按钮链 ids={ids}; 理由: {(payload.get('reason') or '')[:80]}")
    elif kind == "warn":
        print(f"[!] {payload.get('message')}")
    elif kind == "error":
        print(f"[ERR] {payload.get('message')}")
    elif kind == "run_done":
        # 由 cli_run() 自己打印汇总
        return


async def cli_run(args: argparse.Namespace) -> int:
    import os

    cfg = load_config(args.config)

    if args.cdp:
        cfg["browser"]["cdp_endpoint"] = args.cdp
    if args.max_pages is not None:
        cfg["crawl"]["max_pages"] = args.max_pages
    if args.no_new_tab:
        cfg["crawl"]["open_new_tab"] = False
    if args.llm_provider:
        cfg["llm"]["provider"] = args.llm_provider
    if args.llm_api_key:
        cfg["llm"]["api_key"] = args.llm_api_key
    elif not cfg["llm"].get("api_key"):
        env_key = os.environ.get("LLM_API_KEY", "")
        if env_key:
            cfg["llm"]["api_key"] = env_key

    output_path = args.output or _default_output_path(args.url)

    print(f"[*] 目标 URL: {args.url}")
    print(f"[*] CDP:      {cfg['browser']['cdp_endpoint']}")
    print(f"[*] 输出:     {output_path}")

    opts = RunOptions(
        url=args.url,
        cdp_endpoint=cfg["browser"]["cdp_endpoint"],
        max_pages=cfg["crawl"]["max_pages"],
        page_wait_ms=cfg["crawl"]["page_wait_ms"],
        same_site_only=cfg["crawl"]["same_site_only"],
        open_new_tab=cfg["crawl"]["open_new_tab"],
        login_wait_seconds=args.login_wait_seconds,
        llm_provider=cfg["llm"].get("provider") or "none",
        llm_api_key=cfg["llm"].get("api_key") or "",
        llm_model=cfg["llm"].get("model") or None,
        llm_base_url=cfg["llm"].get("base_url") or None,
        try_demo=bool(args.try_features),
        demo_text=args.demo_text or "你好，请用一句话介绍你自己。",
        use_vision_locator=bool(args.vision_locator),
        vision_model=args.vision_model or "",
        vision_base_url=args.vision_base_url or "",
        vision_api_key=args.vision_api_key or "",
    )

    if args.try_features:
        print("[*] 试用主功能已启用：登录后会在主输入框输入并提交一次（消耗一次积分），用以评估实际效果。")
    else:
        print("[*] 试用主功能已禁用（--no-try-features）。effect_score 将仅基于文案推断。")

    if args.vision_locator:
        print(
            "[*] 视觉模型识别提交按钮已启用 (model=%s)。首次会调用多模态 LLM，"
            "结果缓存到 ~/.structaiweb/vision_cache.json"
            % (args.vision_model or "qwen-vl-max-latest")
        )

    try:
        final = await run_scrape(opts, on_event=_cli_event_printer)
    except Exception as exc:
        print(f"[ERR] 爬取失败: {exc}")
        return 1

    if not final["visited_pages"]:
        print("[!] 没有抓到任何页面，退出。")
        return 1

    if args.keep_snapshots:
        # 保留快照需要从 explorer 直接拿；这里 runner 没暴露 snapshots，
        # 简单方案：保留参数兼容性，但不再写 snapshots 字段。
        # 真正调试场景请用 GUI 或加自定义 on_event 收集。
        pass

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as f:
        json.dump(final, f, ensure_ascii=False, indent=2)

    login_encounters = final.get("login_encounters") or []
    print("\n" + "=" * 60)
    print(f"[OK] 结果已写入: {output_path}")
    if login_encounters:
        print(f"[!]  本次共触发登录拦截 {len(login_encounters)} 次:")
        for i, ev in enumerate(login_encounters, 1):
            print(f"     {i}. [{ev['trigger']}] {ev['url']}")
            for r in ev.get("reasons", []):
                print(f"        - {r}")
    else:
        print("[i]  本次未触发任何登录拦截（页面公开可访问）。")
    print("=" * 60)
    print(json.dumps(final["data"], ensure_ascii=False, indent=2))
    return 0


def main() -> None:
    args = parse_args()
    try:
        exit_code = asyncio.run(cli_run(args))
    except KeyboardInterrupt:
        print("\n[!] 用户中断。")
        exit_code = 130
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
