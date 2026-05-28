"""登录拦截检测：通用启发式判断当前页面是否在要求用户登录。

我们刻意避免针对任何特定站点写规则，而是通过多种证据综合判断：
1) URL 路径包含 login/signin/sign-in/sso/auth 等关键词
2) 页面里出现 password 类型的 input
3) 标题/正文里出现"请登录""请先登录""sign in / log in to continue"等高置信文本
4) 点击之后整个页面被遮罩，且出现登录关键词
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional
from urllib.parse import urlparse

from playwright.async_api import Page


_LOGIN_URL_PATTERN = re.compile(
    r"(?:^|[/?#&])(?:login|signin|sign-in|sign_in|sso|oauth|auth|passport|register|signup|sign-up)\b",
    re.IGNORECASE,
)

_LOGIN_TEXT_PATTERNS = [
    re.compile(r"请\s*(先\s*)?登录", re.IGNORECASE),
    re.compile(r"请先登录后", re.IGNORECASE),
    re.compile(r"登录后\s*(才能|可以)?\s*(使用|查看|访问|继续)", re.IGNORECASE),
    re.compile(r"\bplease\s+(sign|log)\s*in\b", re.IGNORECASE),
    re.compile(r"\b(sign|log)\s*in\s+to\s+continue\b", re.IGNORECASE),
    re.compile(r"\byou\s+(must|need\s+to)\s+(sign|log)\s*in\b", re.IGNORECASE),
]


@dataclass
class LoginDetection:
    is_login_required: bool
    reasons: list[str]


async def detect_login_wall(page: Page) -> LoginDetection:
    """检测当前页面是否在要求登录。"""

    reasons: list[str] = []

    url = page.url or ""
    parsed = urlparse(url)
    path_and_query = (parsed.path or "") + "?" + (parsed.query or "")
    if _LOGIN_URL_PATTERN.search(path_and_query):
        reasons.append(f"URL 路径含登录关键词: {parsed.path}")

    try:
        has_password = await page.evaluate(
            "() => !!document.querySelector('input[type=\"password\"]')"
        )
        if has_password:
            reasons.append("页面里出现 password 输入框")
    except Exception:
        pass

    try:
        visible_text: str = await page.evaluate(
            "() => (document.body && document.body.innerText) ? document.body.innerText.slice(0, 6000) : ''"
        )
    except Exception:
        visible_text = ""

    if visible_text:
        for pat in _LOGIN_TEXT_PATTERNS:
            m = pat.search(visible_text)
            if m:
                reasons.append(f"页面文字命中登录提示: {m.group(0)!r}")
                break

    return LoginDetection(is_login_required=bool(reasons), reasons=reasons)


LoginResolver = Callable[[dict], Awaitable[None]]
"""自定义登录等待协议：调用方传一个 async 函数，签名 ``async def resolver(ctx: dict) -> None``。
当 wait_for_user_login 被触发时会 ``await resolver(ctx)``，等它返回后再继续抓取。

ctx 字典字段：
- ``url``: 当前触发登录拦截的 URL
- ``timeout_seconds``: 调用方建议的最长等待时长（resolver 可以遵守也可以无视）
- ``reasons``: list[str]，登录拦截命中的所有证据
"""


async def wait_for_user_login(
    page: Page,
    original_url: Optional[str] = None,
    timeout_seconds: float = 300.0,
    resolver: Optional[LoginResolver] = None,
    reasons: Optional[list[str]] = None,
) -> None:
    """检测到登录拦截后调用：等用户在浏览器里完成登录，然后继续抓取。

    优先级：
    1) 调用方传了 ``resolver`` → 直接 await（GUI 用这个传入"等用户点按钮"）
    2) stdin 是 tty → 阻塞读取，回车继续（CLI 交互式）
    3) stdin 不是 tty → ``asyncio.sleep(timeout_seconds)`` 兜底（自动化场景）
    """

    import sys

    ctx = {
        "url": page.url,
        "original_url": original_url,
        "timeout_seconds": timeout_seconds,
        "reasons": list(reasons or []),
    }

    if resolver is not None:
        try:
            await resolver(ctx)
        except Exception as exc:
            print(f"[warn] 登录 resolver 异常: {exc}")
    else:
        print("\n" + "=" * 60)
        print("[!] 检测到当前页面需要登录。")
        print("    请在已打开的 Chrome 窗口中完成登录（短信/账号/扫码均可）。")
        print("    登录完成后回到这里按回车继续……")
        print("    若不想登录直接回车也会继续，但抓到的信息可能不完整。")
        print("=" * 60, flush=True)

        interactive = bool(getattr(sys.stdin, "isatty", lambda: False)())

        if interactive:
            loop = asyncio.get_event_loop()
            try:
                await loop.run_in_executor(None, input, "    按回车继续 > ")
            except EOFError:
                print("    [warn] stdin 读取异常，直接继续")
        else:
            print(
                f"    [non-interactive] stdin 不是终端，{int(timeout_seconds)} 秒后自动继续。",
                flush=True,
            )
            await asyncio.sleep(timeout_seconds)

    # 用户登录完之后的两种情况：
    #
    # A) original_url 本身就是登录页（比如 /login?redirect=article-flow）：
    #    登录成功后**前端会自动跳到真实目标页**（/article-flow）。
    #    这种情况下绝对不要再 goto 回登录页，否则会把 redirect 给打断，
    #    让 page 一直卡在登录页，后续根本到不了功能页。
    #
    # B) original_url 是某个被弹了登录浮层的普通页（比如 /dashboard 因为 session 过期
    #    被遮罩）：登录完后 page 可能被 Auth provider 跳到了独立的"登录完成"页，
    #    此时 goto 回原页是合理的。
    is_login_url = False
    if original_url:
        try:
            parsed = urlparse(original_url)
            path_and_query = (parsed.path or "") + "?" + (parsed.query or "")
            is_login_url = bool(_LOGIN_URL_PATTERN.search(path_and_query))
        except Exception:
            is_login_url = False

    if original_url and not is_login_url and page.url != original_url:
        try:
            await page.goto(original_url, wait_until="domcontentloaded", timeout=20000)
            await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass
    else:
        # 不强行 goto。给前端 1~5 秒让它完成自己的 redirect / SPA 路由切换。
        try:
            await page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        await asyncio.sleep(1.0)
