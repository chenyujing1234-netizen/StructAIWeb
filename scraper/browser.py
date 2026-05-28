"""浏览器层：通过 CDP 连接已运行的 Chrome，复用用户登录态。

用户应该用类似下面的命令先把 Chrome 启动起来（推荐使用 start_chrome.bat）：

    chrome.exe --remote-debugging-port=9222 ^
               --user-data-dir="%USERPROFILE%\\StructAIWeb_chrome_profile"

然后这里通过 Playwright 的 connect_over_cdp() 接管这个浏览器。
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Optional
from urllib.parse import urlparse

import httpx
from playwright.async_api import Browser, BrowserContext, Page, async_playwright


log = logging.getLogger("scraper.browser")


@dataclass
class BrowserHandles:
    """爬虫用到的 Playwright 句柄集合。"""

    browser: Browser
    context: BrowserContext
    page: Page


def _normalize_cdp_endpoint(endpoint: str) -> str:
    """把 http://host:port 规范化，并去掉末尾斜杠。"""

    endpoint = endpoint.strip().rstrip("/")
    if not endpoint.startswith("http"):
        endpoint = f"http://{endpoint}"
    return endpoint


def _is_local_host(host: str) -> bool:
    return host.lower() in {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


async def _probe_cdp(endpoint: str, timeout: float = 3.0) -> bool:
    """探测 CDP 是否可达。Chrome 启动时打开了 /json/version 端点。

    重要：本地 127.0.0.1 必须绕过系统/环境代理。Windows 上 Clash/V2Ray 之类
    设置了系统代理（IE 代理）后，httpx 默认 trust_env=True 会把请求送进代理，
    导致返回 502 之类的错误，被误判为"端口未启动"。
    """

    url = f"{endpoint}/json/version"
    host = urlparse(endpoint).hostname or ""
    client_kwargs: dict = {"timeout": timeout}
    if _is_local_host(host):
        client_kwargs["trust_env"] = False
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(url)
            return resp.status_code == 200
    except Exception:
        return False


@asynccontextmanager
async def attach_to_chrome(
    cdp_endpoint: str = "http://127.0.0.1:9222",
    open_new_tab: bool = True,
    keep_page_open: bool = False,
) -> AsyncIterator[BrowserHandles]:
    """连接到已经运行的 Chrome。

    Args:
        cdp_endpoint: Chrome 启动时 ``--remote-debugging-port`` 指定的端点。
        open_new_tab: True 表示新开一个标签页给爬虫使用，避免抢占用户当前标签页。
        keep_page_open: True 表示爬取结束时**不**关闭那个新开的标签页 —— GUI 模式下
            通常希望用户能在浏览器里继续看抓完的页面/试用结果。CLI 默认仍然会关掉
            自己开的 Tab，避免一堆遗留页面。
    """

    endpoint = _normalize_cdp_endpoint(cdp_endpoint)
    # 端口可能刚刚启动还没监听好，最多再等 12 秒
    if not await wait_for_cdp_ready(endpoint, max_seconds=12.0):
        raise RuntimeError(
            "无法连接到 Chrome 调试端口: "
            f"{endpoint}\n请先用 start_chrome.bat 或 GUI 上的【启动调试浏览器】启动 Chrome/Edge。"
        )

    # Playwright 内部访问 CDP 时也可能走系统代理。临时把 NO_PROXY 补上本机地址，
    # 但只对本上下文生效，退出时恢复，避免影响后续 LLM/外网请求。
    host = urlparse(endpoint).hostname or ""
    proxy_env_backup: dict[str, Optional[str]] = {}
    if _is_local_host(host):
        for key in ("NO_PROXY", "no_proxy"):
            proxy_env_backup[key] = os.environ.get(key)
            existing = os.environ.get(key, "")
            extras = "127.0.0.1,localhost,::1"
            os.environ[key] = f"{existing},{extras}" if existing else extras

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(endpoint)

        # connect_over_cdp 总能拿到至少 1 个 context（即用户当前 Chrome 的默认 profile）。
        if not browser.contexts:
            # 极少数情况下首次连接时还没有 context，主动创建一个
            context = await browser.new_context()
        else:
            context = browser.contexts[0]

        if open_new_tab:
            page = await context.new_page()
        else:
            # 如果不开新标签页，则复用当前活动页（取最后一个非空白页）
            page = None
            for candidate in reversed(context.pages):
                if candidate.url and candidate.url != "about:blank":
                    page = candidate
                    break
            if page is None:
                page = await context.new_page()

        try:
            yield BrowserHandles(browser=browser, context=context, page=page)
        finally:
            # 我们没有 launch 这个浏览器（用户自己启动的或 GUI 帮启动的），所以
            # 退出时不会把整个浏览器关掉。
            #
            # 至于"自己开的 Tab"：
            # - keep_page_open=True：保留，便于用户在浏览器里继续看抓完的页面
            # - keep_page_open=False（默认）：关闭，避免遗留太多空 Tab
            #
            # 重要：关闭前先看看浏览器里**除了我们这个 Tab 之外**还剩几个 Tab。
            # Chromium 在 ``--user-data-dir=...`` + 关掉最后一个 Tab 时会自动退出整个
            # 浏览器进程（默认行为），CDP 端口会随之关闭。这对**批量任务**致命——
            # 第一项关 Tab 后第二项 attach_to_chrome 就连不上 9222 了。
            # 所以"我们是浏览器里最后一个 Tab"时不关，保留它当占位以维持 CDP 可用。
            should_close = open_new_tab and not keep_page_open
            try:
                if should_close and not page.is_closed():
                    all_pages: list = []
                    for ctx in browser.contexts:
                        all_pages.extend(ctx.pages)
                    others = [p for p in all_pages if p is not page and not p.is_closed()]
                    if not others:
                        log.info(
                            "attach_to_chrome 退出：浏览器只剩这一个 Tab，"
                            "关掉它会让浏览器进程整体退出 → 保留它以维持 CDP 端口可用（url=%s）",
                            page.url,
                        )
                    else:
                        log.info(
                            "attach_to_chrome 退出：关闭爬虫自己开的 Tab %s（浏览器里还有 %d 个其它 Tab）",
                            page.url, len(others),
                        )
                        await page.close()
                elif open_new_tab:
                    log.info(
                        "attach_to_chrome 退出：保留爬虫自己开的 Tab %s（keep_page_open=True）",
                        page.url,
                    )
            except Exception:
                log.exception("关闭爬虫自开 Tab 失败")
            # 恢复代理环境变量
            for key, value in proxy_env_backup.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def find_chromium_executable() -> Optional[str]:
    """查找系统里可用的 Chromium 内核浏览器路径。

    优先级：Chrome > Edge（Edge 在大多数 Windows 11 上默认就有）。
    Playwright 自带的 chromium 不可靠（需要 ``playwright install`` 完成且版本对得上），
    所以这里**只考虑系统浏览器**。
    """

    candidates = [
        # Chrome
        os.path.join(os.environ.get("ProgramFiles", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LocalAppData", ""), "Google", "Chrome", "Application", "chrome.exe"),
        # Edge
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("ProgramFiles", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
    ]
    for p in candidates:
        if p and os.path.exists(p):
            return p
    return None


def launch_debug_browser(
    port: int = 9222,
    user_data_dir: Optional[str] = None,
    headless: bool = False,
    extra_args: Optional[list[str]] = None,
) -> tuple[subprocess.Popen, str]:
    """启动一个带 ``--remote-debugging-port`` 的 Chrome/Edge 实例。

    - ``headless=False`` 时是**有头窗口**，用户能看到、能登录
    - 使用独立 ``user_data_dir``，不污染日常浏览器配置
    - 返回 (Popen, 实际使用的可执行路径) 方便上层显示日志

    要等端口真正可用，调用 ``await wait_for_cdp_ready()``。
    """

    exe = find_chromium_executable()
    if exe is None:
        raise RuntimeError(
            "未在系统中找到 chrome.exe 或 msedge.exe。\n"
            "请安装 Google Chrome 或 Microsoft Edge，或手动用 start_chrome.bat 启动。"
        )

    profile = user_data_dir or str(Path.home() / "StructAIWeb_chrome_profile")
    Path(profile).mkdir(parents=True, exist_ok=True)

    args = [
        exe,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if headless:
        args.append("--headless=new")
        args.append("--disable-gpu")
    if extra_args:
        args.extend(extra_args)

    # 让浏览器作为完全独立的进程跑，不阻塞 Python，也不在 Python 退出时跟着退
    creationflags = 0
    if os.name == "nt":
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        creationflags = 0x00000008 | 0x00000200

    log.info("launch_debug_browser: exe=%s port=%s profile=%s headless=%s",
             exe, port, profile, headless)
    proc = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        close_fds=True,
    )
    log.info("launch_debug_browser: subprocess pid=%s", proc.pid)
    return proc, exe


async def wait_for_cdp_ready(endpoint: str, max_seconds: float = 15.0) -> bool:
    """轮询 CDP 端点，直到可达或超时。"""

    deadline = time.time() + max_seconds
    while time.time() < deadline:
        if await _probe_cdp(endpoint, timeout=1.5):
            return True
        await asyncio.sleep(0.4)
    return False


async def is_cdp_ready(endpoint: str) -> bool:
    """一次性探测 CDP 是否就绪。"""

    return await _probe_cdp(endpoint, timeout=1.5)


async def safe_goto(page: Page, url: str, wait_ms: int = 2500) -> Optional[str]:
    """安全地导航并等待页面稳定。返回最终 URL，失败时返回 None。

    针对 React/Vue 这种 SPA：先等 networkidle，再 sleep wait_ms 给前端首屏渲染；
    然后**额外尝试**等到 ``<footer>`` 出现（很多站点的 footer 是 lazy-mount，
    探索器又特别依赖 footer 链接来发现 pricing/credits/FAQ 等子页面）。footer
    等待不强求（最多 1.5s），失败也不影响主流程。

    导航本身用**三级降级**：``domcontentloaded`` → ``load`` → ``commit``。
    很多反爬中间页 / 重型 SPA 不会触发 DOMContentLoaded 或 load 事件，
    严格策略会超时；降级到 ``commit`` 只要 navigation 提交就算成功，
    后面靠 ``networkidle`` + ``wait_ms`` sleep 给页面留渲染时间。
    """

    nav_strategies: list[tuple[str, int]] = [
        ("domcontentloaded", 20000),
        ("load", 12000),
        ("commit", 8000),
    ]
    nav_ok = False
    last_exc: Optional[BaseException] = None
    for wait_until, timeout in nav_strategies:
        try:
            await page.goto(url, wait_until=wait_until, timeout=timeout)
            if wait_until != "domcontentloaded":
                log.info(
                    "safe_goto: 严格策略失败，降级到 wait_until=%s 后成功 url=%s",
                    wait_until, url,
                )
            nav_ok = True
            break
        except Exception as exc:
            last_exc = exc
            log.warning(
                "safe_goto: wait_until=%s 超时/失败 url=%s err=%s",
                wait_until, url, str(exc).splitlines()[0][:120],
            )

    if not nav_ok:
        msg = str(last_exc).splitlines()[0][:200] if last_exc else "unknown"
        print(f"  [warn] 打开 {url} 失败（三级降级都不行）: {msg}")
        # 网站反爬常见特征：net::ERR_CONNECTION_RESET / net::ERR_ABORTED / TimedOut
        # 这种情况页面 URL 通常是 chrome-error://...，告诉调用方"不是工具 bug，是被站点拒了"
        return None

    # 给前端框架（React/Vue/SPA）一点时间完成首屏渲染
    try:
        await page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:
        pass
    await asyncio.sleep(wait_ms / 1000)

    # 额外尝试等到 footer 出现，避免 SPA 漏抓 footer 导航链接
    try:
        await page.wait_for_selector("footer", state="attached", timeout=1500)
    except Exception:
        pass

    return page.url
