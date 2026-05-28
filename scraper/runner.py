"""统一的爬取流程入口。CLI 入口（main.py）和 GUI 入口（gui.py）都通过它来运行。

设计要点：
- 通过 ``on_event`` 回调把生命周期事件（开始访问、抓到快照、登录拦截、LLM 调用 …）传出来；
  CLI 把回调实现成打印日志；GUI 把回调实现成 ``queue.put()``。
- 通过 ``login_resolver`` 替换默认的"按回车继续"逻辑：
  CLI 不传，走默认；GUI 传一个等待 ``threading.Event`` 的 async 函数。
- 增量启发式：每抓到一个新快照就跑一次 ``heuristic_basics()``，
  把当前的字段值通过 ``on_event("data_update", ...)`` 推给 GUI，实现"实时刷新"。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, dataclass, field
from typing import Awaitable, Callable, Optional

from .browser import attach_to_chrome
from .explorer import EventCallback, explore, try_click_primary_cta
from .extractor import PageSnapshot, heuristic_basics
from .llm_analyzer import call_llm, resolve_llm_settings
from .login_guard import LoginResolver, detect_login_wall, wait_for_user_login
from . import vision_locator
from .browser import safe_goto


log = logging.getLogger("scraper.runner")


@dataclass
class RunOptions:
    """一次爬取所需的全部参数。"""

    url: str
    cdp_endpoint: str = "http://127.0.0.1:9222"
    max_pages: int = 12
    page_wait_ms: int = 2500
    same_site_only: bool = True
    open_new_tab: bool = True
    login_wait_seconds: float = 300.0
    llm_provider: str = "none"
    llm_api_key: str = ""
    llm_model: Optional[str] = None
    llm_base_url: Optional[str] = None
    # 是否尝试实际使用主功能（会消耗一次积分，用以评估 effect/usability）。默认开启。
    try_demo: bool = True
    demo_text: str = "你好，请用一句话介绍你自己。"
    # 爬取结束后是否保留爬虫自己开的 Tab。GUI 模式下通常希望保留，
    # 让用户可以在浏览器里继续看抓完/试用完的页面；CLI 默认关闭以保持整洁。
    keep_browser_open: bool = False
    # —— 视觉模型辅助识别"该点哪个按钮" ——
    # 开启后会在试用主功能前对页面截图，把所有按钮叠加红色编号，让视觉模型选出真正的
    # 提交按钮链；识别结果以指纹形式持久化到 ~/.structaiweb/vision_cache.json，
    # 同站点二次访问直接用缓存，跳过模型调用。
    # base_url / api_key 默认复用上面 LLM 配置；
    # vision_model 单独设置（默认 qwen-vl-max-latest，跑在阿里百炼 OpenAI 兼容端点上）。
    use_vision_locator: bool = False
    vision_model: str = ""
    vision_base_url: str = ""  # 留空时复用 llm_base_url
    vision_api_key: str = ""   # 留空时复用 llm_api_key


# 内置预设：和 main.DEFAULT_CONFIG 保持一致。
LLM_PRESETS: dict = {
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
    },
    "dashscope": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
    },
}


def _build_llm_cfg(opts: "RunOptions | TrainOptions") -> dict:
    """把 *Options 里的 LLM 字段转成 resolve_llm_settings 期望的 dict 形态。"""

    return {
        "provider": opts.llm_provider or "none",
        "base_url": opts.llm_base_url or "",
        "model": opts.llm_model or "",
        "api_key": opts.llm_api_key or "",
        "presets": LLM_PRESETS,
    }


@dataclass
class TrainOptions:
    """一次"高精度训练视觉指纹"所需的全部参数。

    与 RunOptions 区别：训练流程不抓字段、不调 LLM 整合、不做多页探索；
    只做"打开页面 → 可选点 CTA 进主功能页 → 跑 train_vision_plan 多次采样"。
    """

    url: str
    cdp_endpoint: str = "http://127.0.0.1:9222"
    page_wait_ms: int = 2500
    open_new_tab: bool = True
    keep_browser_open: bool = True
    # 是否在训练前先尝试点击主 CTA（从入口页跳进主功能页再训练）。
    # 通常用户应该直接把目标 URL 填成主功能页（如 https://codewisp.ai/create），
    # 那时这个开关可以关掉；如果用户填的是首页，建议打开。
    auto_click_cta: bool = False
    # 训练采样次数（1~6）。默认 3：分别滚动到 top / middle / bottom 各采一次。
    samples: int = 3
    # 训练时用来"假装试用"的示例文本，决定模型挑选按钮时的语义偏好。
    demo_text: str = "Hello, please introduce yourself in one sentence."
    # —— 视觉模型 + 复用 LLM 配置 ——
    llm_provider: str = "none"
    llm_api_key: str = ""
    llm_model: Optional[str] = None
    llm_base_url: Optional[str] = None
    vision_model: str = ""       # 默认 qwen-vl-max-latest
    vision_base_url: str = ""    # 留空时复用 llm_base_url
    vision_api_key: str = ""     # 留空时复用 llm_api_key


async def run_scrape(
    opts: RunOptions,
    on_event: Optional[EventCallback] = None,
    login_resolver: Optional[LoginResolver] = None,
) -> dict:
    """执行一次完整的爬取并返回最终结果。

    返回 dict 包含：
    - start_url, result_source, visited_pages, login_encounters, data
    - 如果调用方需要快照本身，可以从 on_event 中收集。
    """

    emit: EventCallback = on_event or (lambda kind, payload: None)

    log.info(
        "run_scrape start: url=%s cdp=%s max_pages=%s llm=%s",
        opts.url, opts.cdp_endpoint, opts.max_pages, opts.llm_provider,
    )
    emit("run_start", {"url": opts.url, "cdp_endpoint": opts.cdp_endpoint})

    login_encounters: list[dict] = []
    demo_runs: list[dict] = []

    if opts.try_demo:
        log.info("已开启试用主功能：登录后会尝试在主输入框中输入一次文本并触发提交（消耗一次积分）")
        emit(
            "demo_enabled",
            {
                "text": opts.demo_text,
                "warning": "将在主功能输入框中输入文本并提交，消耗一次积分",
            },
        )

    # 解析视觉模型配置：可独立配置，也可复用上面的 LLM 配置
    vision_base_url = ""
    vision_api_key = ""
    vision_model = ""
    if opts.try_demo and opts.use_vision_locator:
        vision_base_url = opts.vision_base_url or opts.llm_base_url or ""
        vision_api_key = opts.vision_api_key or opts.llm_api_key or ""
        # 默认走阿里百炼上的多模态模型（OpenAI 兼容协议）
        vision_model = opts.vision_model or "qwen-vl-max-latest"
        # 若 provider 已选了预设（如 dashscope）但 vision_base_url 没显式给，沿用预设
        if not vision_base_url and opts.llm_provider in LLM_PRESETS:
            vision_base_url = LLM_PRESETS[opts.llm_provider].get("base_url", "")
        if not (vision_base_url and vision_api_key and vision_model):
            log.warning(
                "视觉模型识别已开启但配置不完整：base_url=%s, model=%s, api_key=%s。"
                "将回退到 score 启发式。",
                bool(vision_base_url), vision_model, "***" if vision_api_key else "(空)",
            )
            vision_base_url = ""
            vision_api_key = ""
            vision_model = ""
        else:
            log.info(
                "已开启视觉模型识别提交按钮: model=%s @ %s（缓存: ~/.structaiweb/vision_cache.json）",
                vision_model, vision_base_url,
            )
            emit(
                "vision_enabled",
                {"model": vision_model, "base_url": vision_base_url},
            )

    def _push_data_update(snaps: list[PageSnapshot]) -> None:
        """每抓到新快照就跑一次启发式整合并推给 GUI。"""

        try:
            data = heuristic_basics(snaps, start_url=opts.url)
        except Exception as exc:
            emit("warn", {"message": f"启发式整合失败: {exc}"})
            return
        emit(
            "data_update",
            {
                "source": "heuristic",
                "data": data,
                "visited_pages": [s.url for s in snaps],
            },
        )

    try:
        async with attach_to_chrome(
            cdp_endpoint=opts.cdp_endpoint,
            open_new_tab=opts.open_new_tab,
            keep_page_open=opts.keep_browser_open,
        ) as handles:
            log.info("已连接 Chrome/Edge, 开始 explore")
            snapshots = await explore(
                page=handles.page,
                start_url=opts.url,
                max_pages=opts.max_pages,
                page_wait_ms=opts.page_wait_ms,
                same_site_only=opts.same_site_only,
                login_wait_seconds=opts.login_wait_seconds,
                login_log=login_encounters,
                on_event=on_event,
                login_resolver=login_resolver,
                on_snapshots_changed=_push_data_update,
                try_demo=opts.try_demo,
                demo_text=opts.demo_text,
                demo_results=demo_runs,
                vision_base_url=vision_base_url,
                vision_api_key=vision_api_key,
                vision_model=vision_model,
            )
            log.info("explore 结束: %d 个快照", len(snapshots))
    except Exception as exc:
        log.exception("探索阶段失败")
        emit("error", {"message": f"探索阶段失败: {exc}"})
        raise

    if not snapshots:
        emit("error", {"message": "没有抓到任何页面"})
        return {
            "start_url": opts.url,
            "result_source": "none",
            "visited_pages": [],
            "login_encounters": login_encounters,
            "data": heuristic_basics([], start_url=opts.url),
        }

    # 启发式兜底
    result = heuristic_basics(snapshots, start_url=opts.url)
    result_source = "heuristic"

    # 可选：LLM 整合
    llm_cfg = resolve_llm_settings(_build_llm_cfg(opts))
    if llm_cfg is not None:
        base_url, model, api_key = llm_cfg
        log.info("调用 LLM: provider=%s model=%s base_url=%s", opts.llm_provider, model, base_url)
        emit("llm_start", {"provider": opts.llm_provider, "model": model, "base_url": base_url})
        try:
            llm_result = await call_llm(
                snapshots=snapshots,
                start_url=opts.url,
                base_url=base_url,
                api_key=api_key,
                model=model,
                demo_runs=demo_runs or None,
            )
            for k, v in llm_result.items():
                if v not in (None, "", []):
                    result[k] = v
            result_source = f"llm:{model}"
            log.info("LLM 整合完成, source=%s", result_source)
            emit("llm_done", {"model": model})
        except Exception as exc:
            log.exception("LLM 整合失败，回退启发式")
            emit("warn", {"message": f"LLM 整合失败，保留启发式结果: {exc}"})

    final = {
        "start_url": opts.url,
        "result_source": result_source,
        "visited_pages": [s.url for s in snapshots],
        "login_encounters": login_encounters,
        "demo_runs": demo_runs,
        "data": result,
    }
    emit(
        "data_update",
        {
            "source": result_source,
            "data": result,
            "visited_pages": final["visited_pages"],
        },
    )
    emit("run_done", {"result_source": result_source, "snapshots": len(snapshots)})
    return final


def _resolve_vision_cfg(opts: "RunOptions | TrainOptions") -> tuple[str, str, str]:
    """从 *Options 里推导出 (base_url, api_key, vision_model)。

    顺序：vision_* 显式 > llm_* 复用 > provider 预设的 base_url。
    vision_model 默认 ``qwen-vl-max-latest``（百炼）。
    任一项为空返回三元组里就是空字符串，由调用方决定怎么处理。
    """

    base_url = opts.vision_base_url or opts.llm_base_url or ""
    api_key = opts.vision_api_key or opts.llm_api_key or ""
    model = opts.vision_model or "qwen-vl-max-latest"
    if not base_url and opts.llm_provider in LLM_PRESETS:
        base_url = LLM_PRESETS[opts.llm_provider].get("base_url", "")
    return base_url, api_key, model


async def _ensure_logged_in(
    page,
    *,
    original_url: str,
    stage: str,
    emit: EventCallback,
    login_resolver: Optional[LoginResolver],
    timeout_seconds: float,
) -> bool:
    """在 page 当前 URL 上做一次登录检测；如果命中拦截，调用 ``login_resolver``
    阻塞等用户登录，然后再检测一次。

    返回 ``True`` 表示"现在不在登录墙后（要么本来就没拦截，要么用户登录过了）"；
    返回 ``False`` 表示"用户没有登录"（resolver 直接结束但页面仍在登录页）—— 调用方
    可以选择放弃当前任务、跳到下一个。

    ``stage`` 用于在事件里标识检测时机（``"pre_train"`` / ``"post_cta"`` 等）。
    """

    det = await detect_login_wall(page)
    if not det.is_login_required:
        return True

    log.info(
        "[%s] 触发登录拦截 url=%s reasons=%s",
        stage, page.url, det.reasons,
    )
    emit(
        "login_required",
        {
            "url": page.url,
            "reasons": det.reasons,
            "stage": stage,
            "original_url": original_url,
        },
    )

    await wait_for_user_login(
        page,
        original_url=original_url,
        timeout_seconds=timeout_seconds,
        resolver=login_resolver,
        reasons=det.reasons,
    )
    emit("login_resolved", {"url": page.url, "stage": stage})

    # 用户点了"我已完成登录"之后再确认一次；如果仍然在登录页，就视为"用户跳过了"
    det2 = await detect_login_wall(page)
    if det2.is_login_required:
        log.warning(
            "[%s] 用户点了继续/跳过但页面仍在登录墙后 url=%s",
            stage, page.url,
        )
        return False
    return True


async def run_train_vision(
    opts: TrainOptions,
    on_event: Optional[EventCallback] = None,
    login_resolver: Optional[LoginResolver] = None,
) -> dict:
    """执行一次"高精度视觉指纹训练"。返回训练统计 dict（也会写入本地 cache）。

    成功时返回 ``{"ok": True, "stats": {...}, "plan": {...}}``；
    失败返回 ``{"ok": False, "reason": "...", ...}``。

    关键流程：
    1. 打开 ``opts.url``
    2. **登录检测**：如果命中登录墙，调 ``login_resolver`` 阻塞等用户登录；
       用户没登录就退出（拒绝硬跑——没登录的训练大概率会识别错按钮）
    3. （可选）点击主 CTA → CTA 后再检测一次登录
    4. 跑多采样 + 投票 + 写 cache
    """

    emit: EventCallback = on_event or (lambda kind, payload: None)

    base_url, api_key, model = _resolve_vision_cfg(opts)
    if not (base_url and api_key and model):
        emit(
            "error",
            {
                "message": "视觉模型配置不完整（base_url / api_key / model 至少一项为空），"
                           "无法启动训练。"
            },
        )
        return {
            "ok": False,
            "reason": "missing_vision_config",
            "base_url_ok": bool(base_url),
            "api_key_ok": bool(api_key),
            "model": model,
        }

    log.info(
        "run_train_vision start: url=%s cdp=%s samples=%d model=%s base_url=%s",
        opts.url, opts.cdp_endpoint, opts.samples, model, base_url,
    )
    emit(
        "train_run_start",
        {
            "url": opts.url,
            "samples": opts.samples,
            "model": model,
            "auto_click_cta": opts.auto_click_cta,
        },
    )

    try:
        async with attach_to_chrome(
            cdp_endpoint=opts.cdp_endpoint,
            open_new_tab=opts.open_new_tab,
            keep_page_open=opts.keep_browser_open,
        ) as handles:
            page = handles.page
            log.info("[train] 打开 %s", opts.url)
            final_url = await safe_goto(page, opts.url, wait_ms=opts.page_wait_ms)
            if not final_url:
                # safe_goto 已经在内部尝试了三级 wait_until 降级。彻底失败时给一个
                # 人类可读的诊断（区分"站点反爬"vs"网络/超时"），方便用户在 batch
                # 报告里直接看出"哦不是工具 bug，是被拒了"。
                cur_url = ""
                try:
                    cur_url = page.url or ""
                except Exception:
                    pass
                if cur_url.startswith("chrome-error://"):
                    detail = (
                        f"无法打开 URL: {opts.url} - 站点拒绝服务（page.url=chrome-error://...）"
                        "，常见原因：站点反爬识别到了 --remote-debugging-port 痕迹、"
                        "或本机 IP 被限流。可以试着在浏览器里手动先打开一次该 URL 再重试。"
                    )
                else:
                    detail = (
                        f"无法打开 URL: {opts.url} - 三级 wait_until 降级均超时（"
                        f"当前 page.url={cur_url or 'about:blank'}），常见原因：网络慢、"
                        "代理问题、或该 URL 长期未响应。"
                    )
                emit("error", {"message": detail})
                return {
                    "ok": False,
                    "reason": "goto_failed",
                    "url": opts.url,
                    "detail": detail,
                    "current_page_url": cur_url,
                }

            # **训练前必须保证用户已登录** —— 如果在登录墙后，先停下来等用户登录。
            # 用户拒绝/没登录 → 直接退出训练（继续硬跑只会把指纹训歪）
            logged_in = await _ensure_logged_in(
                page,
                original_url=opts.url,
                stage="pre_train",
                emit=emit,
                login_resolver=login_resolver,
                timeout_seconds=600.0,
            )
            if not logged_in:
                emit(
                    "error",
                    {
                        "message": f"训练前检测到登录拦截但用户未登录，已放弃: {opts.url}"
                    },
                )
                return {
                    "ok": False,
                    "reason": "login_required",
                    "url": page.url,
                }

            if opts.auto_click_cta:
                emit("train_cta_attempt", {"url": page.url})
                cta_url = await try_click_primary_cta(page, emit=emit)
                if cta_url and cta_url != opts.url:
                    log.info("[train] CTA 把页面带到 %s", cta_url)
                    emit("train_cta_done", {"url": cta_url})
                    # 给前端再 reload 一下时间
                    await asyncio.sleep(1.0)
                    # CTA 点击常会触发"必须登录才能进主功能页"的二次登录墙
                    logged_in2 = await _ensure_logged_in(
                        page,
                        original_url=cta_url,
                        stage="post_cta",
                        emit=emit,
                        login_resolver=login_resolver,
                        timeout_seconds=600.0,
                    )
                    if not logged_in2:
                        emit(
                            "error",
                            {
                                "message": f"CTA 跳转后检测到登录拦截但用户未登录，已放弃: {cta_url}"
                            },
                        )
                        return {
                            "ok": False,
                            "reason": "login_required_after_cta",
                            "url": page.url,
                        }
                else:
                    log.info("[train] 未找到 CTA 或未发生跳转，留在 %s 训练", page.url)

            plan, stats = await vision_locator.train_vision_plan(
                page,
                base_url=base_url,
                api_key=api_key,
                model=model,
                demo_text=opts.demo_text,
                samples=opts.samples,
                emit=emit,
            )

            if plan is None:
                return {"ok": False, "reason": "training_failed", "stats": stats}
            return {
                "ok": True,
                "stats": stats,
                "plan": plan.to_dict(),
                "cache_file": str(vision_locator.cache_path()),
            }
    except Exception as exc:
        log.exception("run_train_vision crashed")
        emit("error", {"message": f"训练流程异常: {exc}（详见日志）"})
        return {"ok": False, "reason": f"exception: {exc}"}
