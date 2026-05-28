"""网站探索调度：从起始 URL 出发，按"价值优先级"访问站内相关页面。

我们不是无脑爬取全站，而是只挑对填充字段有帮助的页面：
- 首页
- 关于 / About
- 定价 / Pricing
- 功能 / Features / 能力
- 帮助 / Docs / FAQ
- 联系我们 / Contact（用来识别 developer）

每个页面访问完都会调用一次 login_guard 检测，如果命中就暂停等待用户登录。
"""

from __future__ import annotations

import asyncio
import logging
import re
import tldextract
from dataclasses import dataclass
from typing import Awaitable, Callable, Iterable, Optional
from urllib.parse import urlparse

from playwright.async_api import Page

from . import vision_locator

from .browser import safe_goto
from .extractor import PageSnapshot, extract_sections, extract_snapshot
from .login_guard import LoginResolver, detect_login_wall, wait_for_user_login


log = logging.getLogger("scraper.explorer")

# 试用主功能时跳过的 URL 关键词（登录/注册/支付页等）
_DEMO_SKIP_URL_KEYWORDS = (
    "/login", "/signin", "/sign-in", "/log-in",
    "/register", "/signup", "/sign-up",
    "/pay", "/checkout", "/billing", "/subscribe", "/recharge",
    "/topup", "/top-up", "/order", "/buy",
)


EventCallback = Callable[[str, dict], None]
"""事件回调签名：``on_event(kind, payload_dict)``。

可能的 kind:
- ``explore_start``: 开始探索一个 URL，payload={url, max_pages}
- ``visit_page``: 开始访问一个候选页面，payload={index, total, url, score, label}
- ``page_snapshot``: 拿到一个页面的快照，payload={url, title, h1}
- ``section_added``: 把某 section 加进快照列表，payload={url, anchor, total_sections}
- ``cta_attempt``: 点击主 CTA 前后，payload={text, jumped_to|None}
- ``login_required``: 触发登录拦截，payload={trigger, url, reasons}
- ``login_resolved``: 登录暂停结束（用户操作或超时），payload={url}
- ``new_candidates``: 发现新候选链接，payload={count, top}
- ``explore_done``: 探索结束，payload={snapshots_count}
"""


def _noop_emit(kind: str, payload: dict) -> None:
    pass


# 关键词 -> 优先级权重（越大越优先）。完全是经验值，与具体站点无关。
KEYWORD_WEIGHTS: list[tuple[re.Pattern, int]] = [
    # 积分 / 充值 / 钱包 / credits —— 这通常是付费墙的另一种形式，权重最高
    (
        re.compile(
            r"积分(?:中心|说明|商店|商城)?|余额|充值|钱包|开通会员|VIP\b"
            r"|credits?\b|balance|recharge|top.?up|wallet|billing\b|purchase\b",
            re.IGNORECASE,
        ),
        110,
    ),
    (re.compile(r"(?:^|[/?#])pricing\b", re.IGNORECASE), 100),
    (re.compile(r"价格|定价|套餐|订阅|收费|会员|商业化", re.IGNORECASE), 100),
    (re.compile(r"(?:^|[/?#])plans?\b", re.IGNORECASE), 90),
    (re.compile(r"(?:^|[/?#])features?\b", re.IGNORECASE), 80),
    (re.compile(r"功能|特性|能力|应用场景|适用场景|使用场景|场景", re.IGNORECASE), 80),
    (re.compile(r"产品(?:介绍|功能|特性|能力)?|创作流程|工作流", re.IGNORECASE), 75),
    (re.compile(r"(?:^|[/?#])about\b", re.IGNORECASE), 70),
    (re.compile(r"关于(?:我们)?|公司介绍|品牌故事", re.IGNORECASE), 70),
    (re.compile(r"(?:^|[/?#])(?:solutions?|use[-_]?cases?|industries?)\b", re.IGNORECASE), 60),
    (re.compile(r"解决方案|行业版|案例|客户", re.IGNORECASE), 60),
    (re.compile(r"(?:^|[/?#])(?:docs?|documentation|help|faq|guide|manual)\b", re.IGNORECASE), 50),
    (re.compile(r"文档|帮助|常见问题|教程|指南|手册", re.IGNORECASE), 50),
    (re.compile(r"(?:^|[/?#])(?:contact|company|team)\b", re.IGNORECASE), 30),
    (re.compile(r"联系(?:我们)?|团队|公司", re.IGNORECASE), 30),
    (re.compile(r"(?:^|[/?#])(?:home|index)\b", re.IGNORECASE), 5),
]

# 完全跳过的链接（社交媒体、外部跳转、文件下载等）。
# 注意：分支之间只用一个 `|` 分隔，**绝不能出现 `||`**——那会变成"匹配空字符串"，
# 任何 URL 都会被命中，导致 footer 里的所有正常链接全被错误跳过。
SKIP_PATTERNS = re.compile(
    r"\.(?:png|jpe?g|gif|svg|ico|webp|pdf|zip|tar|gz|exe|dmg|mp3|mp4|mov|woff2?)(?:\?|$)"
    r"|^(?:mailto|tel|javascript|sms):"
    r"|github\.com|twitter\.com|x\.com|youtube\.com|youtu\.be|weibo\.com"
    r"|facebook\.com|linkedin\.com|t\.me|discord\.gg|discord\.com",
    re.IGNORECASE,
)

# "试用类" CTA 关键词：可以点击进入产品功能（哪怕弹出登录墙也无所谓）。
# 给每条配权重，最优先点击"立即开始/立即体验/试用"，最后才考虑"注册/登录"。
# 英文 AI 创作类工具常见 CTA 文案（Create / Generate / Make ... 后面跟 0~2 个词）
# 也走高分位 95，避免被"Sign in"（20 分）抢走主 CTA 位置。
CTA_TRY_PATTERNS: list[tuple[re.Pattern, int]] = [
    (re.compile(r"立即(?:体验|试用|开始|创作|使用)", re.IGNORECASE), 100),
    (re.compile(r"开始(?:创作|生成|对话|使用|体验|试用)", re.IGNORECASE), 95),
    # codewisp 的 "Create Game"、runway 的 "Generate Video"、midjourney 的 "Imagine" 等
    (
        re.compile(
            r"^(?:Create|Generate|Make|Build|Compose|Design|Imagine|Draw|Render|Launch)"
            r"(?:\s+\w+){0,2}$",
            re.IGNORECASE,
        ),
        95,
    ),
    (re.compile(r"免费(?:试用|体验|使用|开始)|开始免费", re.IGNORECASE), 90),
    (re.compile(r"马上体验|去使用|体验一下", re.IGNORECASE), 80),
    (
        re.compile(
            r"^试用$|Try\s+(?:it|now|free|for\s+free)?|Get\s+Started"
            r"|Start\s+(?:now|free|for\s+free|building|creating)?|Launch\s+App|Open\s+(?:App|Editor|Studio)",
            re.IGNORECASE,
        ),
        75,
    ),
    (re.compile(r"^New\s+\w+$|^\+\s*New", re.IGNORECASE), 60),
    # 这两个放最后兜底——它们也会触发登录拦截，但单纯爬"试用功能页"远没有点"开始创作"更有价值
    (re.compile(r"注册|Sign\s*up|Register", re.IGNORECASE), 30),
    (re.compile(r"^登录$|Log\s*in|Sign\s*in", re.IGNORECASE), 20),
]

# 跟付费/计费相关的按钮，**永远不点**。
CTA_PAY_PATTERN = re.compile(
    r"购买|付费|支付|订阅|升级|加入会员|续费|充值|开通(?:会员|VIP)"
    r"|Pay|Subscribe|Upgrade|Buy|Checkout|Billing",
    re.IGNORECASE,
)


@dataclass
class Candidate:
    url: str
    score: int
    label: str  # 文本（用于日志）


def _same_site(a: str, b: str) -> bool:
    """忽略子域差异，只比较根域。这样 www.foo.com 和 app.foo.com 视为同站。"""

    try:
        ea = tldextract.extract(a)
        eb = tldextract.extract(b)
        return (ea.domain, ea.suffix) == (eb.domain, eb.suffix) and ea.domain != ""
    except Exception:
        return urlparse(a).netloc == urlparse(b).netloc


def score_link(text: str, href: str) -> int:
    """根据链接文字和 URL 打分，越大越值得访问。"""

    score = 0
    blob = f"{text} {href}"
    for pat, w in KEYWORD_WEIGHTS:
        if pat.search(blob):
            score = max(score, w)
    return score


def pick_candidates(
    snapshot: PageSnapshot,
    base_url: str,
    visited: set[str],
    same_site_only: bool = True,
    max_candidates: int = 20,
) -> list[Candidate]:
    """从一个页面快照里挑出值得继续访问的链接。

    注意：我们**不再**直接丢掉锚点链接。锚点链接（``/home#pricing``）会被
    转化成 ``base_url`` 的同一 URL，但 explorer 的 sections 抽取阶段已经把
    每个 anchor section 单独存了一份快照，所以这里看到 anchor 时直接跳过即可。
    真正能跳子页的链接（不同 path 或不同 query）才进候选。
    """

    out: list[Candidate] = []
    seen_urls: set[str] = set()
    for text, href in snapshot.nav_links:
        if not href:
            continue
        if SKIP_PATTERNS.search(href):
            continue
        if same_site_only and not _same_site(base_url, href):
            continue
        norm = href.split("#")[0]
        if not norm:
            continue
        # 纯锚点链接，目标 URL 与当前页一致 → 跳过（sections 已经覆盖了）
        if norm == snapshot.url.split("#")[0] or norm == base_url.split("#")[0]:
            continue
        if norm in visited or norm in seen_urls:
            continue
        s = score_link(text, href)
        if s <= 0:
            continue
        seen_urls.add(norm)
        out.append(Candidate(url=norm, score=s, label=text))

    out.sort(key=lambda c: c.score, reverse=True)
    return out[:max_candidates]


async def try_click_primary_cta(
    page: Page,
    emit: EventCallback = _noop_emit,
) -> Optional[str]:
    """在当前页面找一个"试用类"主 CTA 按钮点一下。

    - 命中 CTA_TRY_PATTERNS 的可见可点击元素优先级最高
    - 命中 CTA_PAY_PATTERN 的元素**绝对不点**（避免付费）
    - 点击后等待页面跳转或新 modal 出现
    - 返回点击后的新 URL；如果点击没造成 URL 变化也返回当前 URL（可能弹了登录 modal）；
      没找到合适按钮则返回 None
    """

    try:
        candidates = await page.evaluate(
            r"""() => {
                const visible = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width < 8 || r.height < 8) return false;
                    const style = window.getComputedStyle(el);
                    if (style.visibility === 'hidden' || style.display === 'none' || parseFloat(style.opacity || '1') < 0.1) return false;
                    return true;
                };
                const out = [];
                document.querySelectorAll('a, button, [role="button"], .btn, .button').forEach((el, idx) => {
                    if (!visible(el)) return;
                    const t = (el.innerText || el.textContent || '').trim();
                    if (!t || t.length > 20) return;
                    const href = el.getAttribute('href') || '';
                    out.push({idx, text: t, href});
                });
                return out;
            }"""
        )
    except Exception as exc:
        print(f"    [warn] 列出 CTA 候选失败: {exc}")
        return None

    scored: list[tuple[int, int, str]] = []  # (score, idx, text)
    for c in candidates:
        text = (c.get("text") or "").strip()
        if not text:
            continue
        if CTA_PAY_PATTERN.search(text):
            continue
        best_score = 0
        for pat, weight in CTA_TRY_PATTERNS:
            if pat.search(text):
                best_score = max(best_score, weight)
        if best_score <= 0:
            continue
        scored.append((best_score, c["idx"], text))

    if not scored:
        return None

    scored.sort(key=lambda t: (-t[0], t[1]))
    _, chosen_idx, chosen_text = scored[0]

    old_url = page.url
    print(f"    [cta] 尝试点击主 CTA: {chosen_text!r}")
    emit("cta_attempt", {"text": chosen_text, "jumped_to": None})
    try:
        clicked = await page.evaluate(
            r"""(targetIdx) => {
                let i = -1;
                let found = null;
                document.querySelectorAll('a, button, [role="button"], .btn, .button').forEach(el => {
                    i++;
                    if (i === targetIdx) found = el;
                });
                if (!found) return false;
                found.scrollIntoView({block: 'center'});
                found.click();
                return true;
            }""",
            chosen_idx,
        )
    except Exception as exc:
        print(f"    [warn] CTA 点击失败: {exc}")
        return None

    if not clicked:
        return None

    # 等页面有变化
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=8000)
    except Exception:
        pass
    try:
        await page.wait_for_load_state("networkidle", timeout=4000)
    except Exception:
        pass
    await asyncio.sleep(0.8)

    new_url = page.url
    if new_url and new_url != old_url:
        print(f"    [cta] 跳转到: {new_url}")
        emit("cta_attempt", {"text": chosen_text, "jumped_to": new_url})
        return new_url
    # 没跳转，但可能弹了 modal（比如登录浮层），交给登录检测判断
    print(f"    [cta] 点击后未跳转，URL 仍是 {new_url}")
    emit("cta_attempt", {"text": chosen_text, "jumped_to": None, "no_jump": True})
    return new_url


# ---- 主功能试用 ------------------------------------------------------------

# 试用按钮关键词（按权重排）。注意：必须排除 CTA_PAY_PATTERN 命中的词。
# 同时匹配按钮的 innerText / aria-label / title，避免漏掉只有图标无文字的按钮。
DEMO_SUBMIT_PATTERNS: list[tuple[re.Pattern, int]] = [
    (re.compile(r"^生成$|开始生成|立即生成|一键生成", re.IGNORECASE), 100),
    (re.compile(r"^发送$|^提交$|开始创作|开始对话|开始聊天|开始写作", re.IGNORECASE), 90),
    (re.compile(r"^Generate$|^Send$|^Submit$|^Create$|^Run$", re.IGNORECASE), 70),
    (re.compile(r"试一下|试试看|开始试用", re.IGNORECASE), 60),
    # 单字符/单图标的"发送"按钮（laughchat 的 send-btn 就是 ↑ 一个字符）
    (re.compile(r"^[↑↗→➤➔➢➜⏎⇧🚀✈⮕📨📤]$"), 55),
]

# 当按钮无明显文字时，看它的 class / aria-label / title（很多发送按钮 class 含 send/submit/generate）。
DEMO_SUBMIT_ATTR_PATTERNS: list[tuple[re.Pattern, int]] = [
    (re.compile(r"(?:^|[-_\s])(send|submit|generate|run)(?:[-_\s]|btn|button|$)", re.IGNORECASE), 95),
    (re.compile(r"chat[-_]?(?:send|submit)|message[-_]?send", re.IGNORECASE), 95),
    (re.compile(r"发送|提交|生成|开始创作|开始对话", re.IGNORECASE), 95),
]


async def try_demo_main_feature(
    page: Page,
    demo_text: str = "你好，请用一句话介绍你自己。",
    emit: EventCallback = _noop_emit,
    wait_seconds: float = 30.0,
    min_growth: int = 120,
    # 视觉模型相关参数；任一字段为空都视为禁用视觉路径，自动回退到 score 启发式。
    vision_base_url: str = "",
    vision_api_key: str = "",
    vision_model: str = "",
) -> Optional[dict]:
    """尝试在当前页面找到主功能输入框，输入一句话并点提交，抓取输出。

    **会消耗账户余额/积分**，调用方必须自己保证用户已经授权。

    返回 ``{"input": str, "output": str, "url": str}``；找不到则返回 None。
    """

    log.info("[demo] 尝试在 %s 试用主功能（可能消耗一次积分）", page.url)
    emit("demo_start", {"url": page.url})

    # 1) 找候选输入框
    try:
        inputs = await page.evaluate(
            r"""() => {
                const visible = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width < 80 || r.height < 24) return false;
                    const style = window.getComputedStyle(el);
                    if (style.visibility === 'hidden' || style.display === 'none' || parseFloat(style.opacity || '1') < 0.1) return false;
                    return true;
                };
                const out = [];
                // textarea
                document.querySelectorAll('textarea').forEach((el, idx) => {
                    if (!visible(el)) return;
                    const r = el.getBoundingClientRect();
                    out.push({kind: 'textarea', idx, area: r.width * r.height, placeholder: el.placeholder || '', name: el.name || ''});
                });
                // contenteditable
                document.querySelectorAll('[contenteditable="true"], [contenteditable=""]').forEach((el, idx) => {
                    if (!visible(el)) return;
                    const r = el.getBoundingClientRect();
                    out.push({kind: 'editable', idx, area: r.width * r.height, placeholder: el.getAttribute('placeholder') || el.getAttribute('data-placeholder') || '', name: ''});
                });
                // input[type=text|search]，作为兜底
                document.querySelectorAll('input[type="text"], input[type="search"], input:not([type])').forEach((el, idx) => {
                    if (!visible(el)) return;
                    // 排除密码框附近的搜索框
                    if ((el.placeholder || '').match(/密码|password/i)) return;
                    const r = el.getBoundingClientRect();
                    out.push({kind: 'input', idx, area: r.width * r.height, placeholder: el.placeholder || '', name: el.name || ''});
                });
                return out;
            }"""
        )
    except Exception:
        log.exception("[demo] 列出输入框失败")
        return None

    if not inputs:
        log.info("[demo] 未发现可用输入框，跳过试用")
        emit("demo_skipped", {"reason": "no_input_box"})
        return None

    inputs.sort(key=lambda c: c.get("area", 0), reverse=True)
    target = inputs[0]
    log.info(
        "[demo] 选用输入框: kind=%s area=%s placeholder=%r",
        target["kind"], target.get("area"), (target.get("placeholder") or "")[:40],
    )

    # 2) 写入文本
    safe_text = demo_text.replace("\n", " ").replace("\r", " ")[:200]
    try:
        ok = await page.evaluate(
            r"""({kind, idx, value}) => {
                let el = null;
                if (kind === 'textarea') {
                    el = document.querySelectorAll('textarea')[idx];
                } else if (kind === 'editable') {
                    el = document.querySelectorAll('[contenteditable="true"], [contenteditable=""]')[idx];
                } else if (kind === 'input') {
                    el = document.querySelectorAll('input[type="text"], input[type="search"], input:not([type])')[idx];
                }
                if (!el) return false;
                el.scrollIntoView({block: 'center'});
                el.focus();
                if (kind === 'editable') {
                    el.innerText = value;
                    el.dispatchEvent(new InputEvent('input', {bubbles: true, data: value, inputType: 'insertText'}));
                } else {
                    // 用原生 setter 绕过 React 等框架的受控组件
                    const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value')?.set
                        || Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')?.set;
                    if (setter) setter.call(el, value);
                    else el.value = value;
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                }
                return true;
            }""",
            {"kind": target["kind"], "idx": target["idx"], "value": safe_text},
        )
    except Exception:
        log.exception("[demo] 写入文本失败")
        return None
    if not ok:
        log.info("[demo] 写入文本被前端拒绝，跳过")
        emit("demo_skipped", {"reason": "input_failed"})
        return None

    emit("demo_input", {"text": safe_text})
    # 多等一会儿（1.5s）让输入触发的前端响应（例如根据是否有内容来显示"开始生成"按钮）渲染完
    await asyncio.sleep(1.5)

    # 3) 抓提交前的页面文本，作为差异基线
    try:
        before_text = await page.evaluate("() => document.body.innerText || ''")
    except Exception:
        before_text = ""

    # 4) 找并点击提交按钮。
    #    很多 AI 创作类工具是"两段式提交"：先点输入框旁的 send 图标提交想法，
    #    弹出确认面板（让选模式/选素材/确认参数），再点"开始异步全流程生成"
    #    之类的按钮才真的发起生成。所以这里允许最多点 2 次：
    #      pass 1: 输入框旁边的 send 按钮（通常 cls=send-btn，文本是 ↑）
    #      pass 2: 弹出面板里的"开始生成 / 开始创作"按钮（text 强匹配 90~100 分）
    #    每次都跑同样的 score 逻辑、严格避开付费按钮。

    async def _list_buttons() -> list[dict]:
        """扫一遍当前页面所有可见可点击元素。

        必须返回 ``tag`` 字段——视觉模型的指纹（ButtonFingerprint）会用
        tag 作为强校验，如果 tag 缺失，所有指纹都会判 False 而误判"DOM 重排"。
        """

        try:
            return await page.evaluate(
                r"""() => {
                    const visible = el => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        if (r.width < 8 || r.height < 8) return false;
                        const style = window.getComputedStyle(el);
                        if (style.visibility === 'hidden' || style.display === 'none' || parseFloat(style.opacity || '1') < 0.1) return false;
                        return true;
                    };
                    const out = [];
                    document.querySelectorAll('a, button, [role="button"], .btn, .button, [type="submit"]').forEach((el, idx) => {
                        if (!visible(el)) return;
                        const text = (el.innerText || el.textContent || '').trim();
                        const aria = (el.getAttribute('aria-label') || '').trim();
                        const title = (el.title || '').trim();
                        const cls = (el.className || '').toString().trim();
                        if (!text && !aria && !title && !cls) return;
                        if (text.length > 30) return;
                        out.push({
                            idx,
                            tag: el.tagName,
                            text: text.slice(0, 30),
                            aria: aria.slice(0, 60),
                            title: title.slice(0, 60),
                            cls: cls.slice(0, 120),
                        });
                    });
                    return out;
                }"""
            )
        except Exception:
            log.exception("[demo] 列出按钮失败")
            return []

    def _score_buttons(
        buttons: list[dict],
        skip_signatures: set[str],
    ) -> tuple[list[tuple[int, int, str, str, str]], list[str]]:
        """对按钮打分。返回 (scored, skipped_pay)。

        scored 元素：(score, idx, label, matched_source, signature)
        signature = text|cls 的组合，用来在二轮里跳过已点过的按钮。
        """

        out: list[tuple[int, int, str, str, str]] = []
        skipped: list[str] = []
        for b in buttons:
            text = (b.get("text") or "").strip()
            aria = (b.get("aria") or "").strip()
            title = (b.get("title") or "").strip()
            cls = (b.get("cls") or "").strip()
            if (
                CTA_PAY_PATTERN.search(text)
                or CTA_PAY_PATTERN.search(aria)
                or CTA_PAY_PATTERN.search(title)
                or CTA_PAY_PATTERN.search(cls)
            ):
                skipped.append(text or aria or cls)
                continue
            sig = f"{text}|{cls}"
            if sig in skip_signatures:
                continue
            best = 0
            matched_source = ""
            for pat, w in DEMO_SUBMIT_PATTERNS:
                for s_name, s_val in (("text", text), ("aria", aria), ("title", title)):
                    if s_val and pat.search(s_val):
                        if w > best:
                            best = w
                            matched_source = f"{s_name}={s_val!r}"
            for pat, w in DEMO_SUBMIT_ATTR_PATTERNS:
                for s_name, s_val in (("cls", cls), ("aria", aria), ("title", title)):
                    if s_val and pat.search(s_val):
                        if w > best:
                            best = w
                            matched_source = f"{s_name}={s_val!r}"
            if best <= 0:
                continue
            label = text or aria or title or cls
            out.append((best, b["idx"], label[:40], matched_source, sig))
        out.sort(key=lambda t: (-t[0], t[1]))
        return out, skipped

    async def _click_button(idx: int) -> bool:
        """点击 _list_buttons 列表中的第 idx 个按钮。

        很多前端框架（Vue / React + 自定义事件）对纯 `el.click()` 反应不一致，
        所以我们补一套完整的鼠标事件序列：mousedown -> mouseup -> click。
        点击后给 UI 留 0.5s 渲染时间，避免动作太快肉眼看不到。
        """

        try:
            ok = await page.evaluate(
                r"""(targetIdx) => {
                    let i = -1;
                    let found = null;
                    document.querySelectorAll('a, button, [role="button"], .btn, .button, [type="submit"]').forEach(el => {
                        i++;
                        if (i === targetIdx) found = el;
                    });
                    if (!found) return {ok: false, reason: 'not_found'};
                    found.scrollIntoView({block: 'center', behavior: 'instant'});
                    const rect = found.getBoundingClientRect();
                    const cx = rect.left + rect.width / 2;
                    const cy = rect.top + rect.height / 2;
                    const opts = {bubbles: true, cancelable: true, view: window, clientX: cx, clientY: cy, button: 0};
                    try { found.dispatchEvent(new PointerEvent('pointerdown', opts)); } catch (e) {}
                    try { found.dispatchEvent(new MouseEvent('mousedown', opts)); } catch (e) {}
                    try { found.dispatchEvent(new PointerEvent('pointerup', opts)); } catch (e) {}
                    try { found.dispatchEvent(new MouseEvent('mouseup', opts)); } catch (e) {}
                    try { found.dispatchEvent(new MouseEvent('click', opts)); } catch (e) {}
                    try { found.click(); } catch (e) {}
                    return {ok: true, tag: found.tagName, disabled: !!found.disabled || found.getAttribute('aria-disabled') === 'true'};
                }""",
                idx,
            )
        except Exception:
            log.exception("[demo] 按钮点击失败")
            return False
        if not ok or not ok.get("ok"):
            log.info("[demo] 点击未生效: %s", ok)
            return False
        if ok.get("disabled"):
            log.warning("[demo] 按钮处于 disabled 状态，点击可能被前端忽略")
        await asyncio.sleep(0.5)
        return True

    # ---- 视觉路径：缓存命中 → 直接用；缓存未命中 → 调视觉模型 → 存缓存 ----
    # 这一段会尝试拿到一个"按钮 idx + label"序列。拿到了就跳过 pass1/pass2 启发式。
    submit_labels: list[str] = []
    clicked_sigs: set[str] = set()
    used_vision_plan = False

    vision_idxs: Optional[list[tuple[int, str]]] = None
    plan_source = ""  # "cache" | "vision"

    cached_plan = vision_locator.load_plan(page.url)
    if cached_plan and cached_plan.submit_chain:
        log.info(
            "[demo] 命中视觉缓存（model=%s, chain=%d 步, 录制于 %s）",
            cached_plan.vision_model, len(cached_plan.submit_chain), cached_plan.updated_at,
        )
        emit(
            "vision_cache_hit",
            {
                "chain_size": len(cached_plan.submit_chain),
                "vision_model": cached_plan.vision_model,
                "updated_at": cached_plan.updated_at,
            },
        )
        idxs = await vision_locator.find_buttons_by_fingerprints(
            _list_buttons, cached_plan.submit_chain
        )
        if idxs:
            vision_idxs = idxs
            plan_source = "cache"
        else:
            log.info("[demo] 缓存的指纹在当前 DOM 上未命中，丢弃缓存并尝试重新识别")
            vision_locator.forget_plan(page.url)

    if vision_idxs is None and vision_base_url and vision_api_key and vision_model:
        log.info("[demo] 调用视觉模型重新识别提交按钮链（model=%s）", vision_model)
        emit("vision_start", {"model": vision_model})
        # 标注 → 截图 → 清标注
        buttons_meta, inputs_meta = await vision_locator.annotate_buttons(page)
        try:
            png = await page.screenshot(full_page=True, type="png")
        except Exception:
            log.exception("[demo] 截图失败")
            png = b""
        await vision_locator.clear_annotations(page)
        if buttons_meta and png:
            v_result = await vision_locator.call_vision_api(
                base_url=vision_base_url,
                api_key=vision_api_key,
                model=vision_model,
                image_bytes=png,
                buttons=buttons_meta,
                inputs=inputs_meta,
                demo_text=safe_text,
                url=page.url,
            )
            if v_result:
                emit(
                    "vision_result",
                    {
                        "reason": v_result.get("reason"),
                        "submit_chain_ids": v_result.get("submit_chain_ids"),
                        "input_box_id": v_result.get("input_box_id"),
                    },
                )
                new_plan = vision_locator.build_plan_from_vision_result(
                    v_result, buttons_meta, inputs_meta, vision_model
                )
                if new_plan and new_plan.submit_chain:
                    vision_locator.save_plan(page.url, new_plan)
                    # === 关键：首次识别直接用 buttons_meta[id].dom_idx 精确点击 ===
                    # vision_locator 标注阶段记录的 dom_idx 跟 _list_buttons 用的
                    # 全局 querySelectorAll 索引完全对齐（同一个 selector），
                    # 所以可以直接拿来传给 _click_button，跳过指纹匹配（指纹只用于
                    # 下次"缓存命中"时定位元素，那时 vision API 不会被再调用）。
                    direct_idxs: list[tuple[int, str]] = []
                    button_by_id = {
                        b["id"]: b for b in buttons_meta if "id" in b and "dom_idx" in b
                    }
                    chain_ids = v_result.get("submit_chain_ids") or []
                    for cid in chain_ids:
                        try:
                            cid_int = int(cid)
                        except (TypeError, ValueError):
                            continue
                        b = button_by_id.get(cid_int)
                        if not b:
                            continue
                        label = (
                            b.get("text") or b.get("aria") or b.get("title")
                            or b.get("cls") or ""
                        )[:40]
                        direct_idxs.append((b["dom_idx"], label))
                    if direct_idxs:
                        vision_idxs = direct_idxs
                        plan_source = "vision"
                    else:
                        # 极端情况（vision 返回的 id 不在 buttons_meta 中）走指纹兜底
                        idxs = await vision_locator.find_buttons_by_fingerprints(
                            _list_buttons, new_plan.submit_chain
                        )
                        if idxs:
                            vision_idxs = idxs
                            plan_source = "vision-fingerprint"
                        else:
                            log.warning(
                                "[demo] 视觉识别返回的 ID 既没法直接定位也匹配不到指纹，回退到 score"
                            )
                else:
                    log.info(
                        "[demo] 视觉计划被拒绝（可能命中付费按钮或为空），回退到 score"
                    )
            else:
                log.info("[demo] 视觉模型未返回有效结果，回退到 score")
        else:
            log.info(
                "[demo] 当前页没有可标注的按钮或截图失败，跳过视觉路径（buttons=%d, png_bytes=%d）",
                len(buttons_meta), len(png),
            )

    if vision_idxs:
        # 视觉计划成功 → 按计划顺序点击，每点完留 2.5s 给 UI 切换
        for step, (idx, label) in enumerate(vision_idxs, 1):
            log.info(
                "[demo] 点击提交按钮 (vision pass %d, source=%s): label=%r",
                step, plan_source, label,
            )
            emit(
                "demo_submit",
                {
                    "text": label,
                    "score": -1,
                    "matched": f"vision:{plan_source}",
                    "pass": step,
                },
            )
            if not await _click_button(idx):
                log.warning("[demo] 视觉计划的第 %d 步点击未生效，停止后续点击", step)
                break
            submit_labels.append(label)
            if step < len(vision_idxs):
                await asyncio.sleep(2.5)
        if submit_labels:
            used_vision_plan = True
            # 链点完后让 UI 稳定一下，再重抓 baseline，避免弹出面板里的 UI
            # 文字被算成 AI 新增输出。
            await asyncio.sleep(1.0)
            try:
                before_text = await page.evaluate("() => document.body.innerText || ''")
            except Exception:
                pass

    # ---- 启发式路径（视觉路径未启用或失败时）：pass 1 + pass 2 ----
    if not used_vision_plan:
        # ---- pass 1: 第一次提交 ----
        buttons = await _list_buttons()
        scored, skipped_pay = _score_buttons(buttons, skip_signatures=set())
        if not scored:
            sample_lines = []
            for b in buttons[:10]:
                sample_lines.append(
                    "  text=%r aria=%r cls=%r"
                    % ((b.get("text") or "")[:20], (b.get("aria") or "")[:30], (b.get("cls") or "")[:50])
                )
            log.info(
                "[demo] 没找到合适的提交按钮，跳过\n  已排除付费按钮：%s\n  页面前 10 个按钮：\n%s",
                skipped_pay[:6], "\n".join(sample_lines),
            )
            emit(
                "demo_skipped",
                {
                    "reason": "no_submit_button",
                    "skipped_pay": skipped_pay[:6],
                    "sample": [b for b in buttons[:10]],
                },
            )
            return None

        best_score, btn_idx, btn_text, matched_source, btn_sig = scored[0]
        log.info(
            "[demo] 点击提交按钮 (pass 1): label=%r score=%d matched=%s",
            btn_text, best_score, matched_source,
        )
        emit(
            "demo_submit",
            {"text": btn_text, "score": best_score, "matched": matched_source, "pass": 1},
        )
        if not await _click_button(btn_idx):
            return None

        submit_labels.append(btn_text)
        clicked_sigs.add(btn_sig)

        # ---- pass 2: 两段式提交的次级按钮 ----
        # 等 3 秒让前端弹出确认面板/Modal，然后再扫一次。
        # 只在出现了"新"的强匹配按钮（score >= 90 且不是 pass 1 同 signature）时再点。
        await asyncio.sleep(3.0)
        try:
            secondary_buttons = await _list_buttons()
        except Exception:
            secondary_buttons = []
        if secondary_buttons:
            secondary_scored, _ = _score_buttons(
                secondary_buttons, skip_signatures=clicked_sigs
            )
            if secondary_scored and secondary_scored[0][0] >= 90:
                sec_score, sec_idx, sec_label, sec_matched, sec_sig = secondary_scored[0]
                log.info(
                    "[demo] 检测到次级提交按钮 (pass 2): label=%r score=%d matched=%s",
                    sec_label, sec_score, sec_matched,
                )
                emit(
                    "demo_submit",
                    {"text": sec_label, "score": sec_score, "matched": sec_matched, "pass": 2},
                )
                if await _click_button(sec_idx):
                    submit_labels.append(sec_label)
                    clicked_sigs.add(sec_sig)
                    # 二段提交真正落地后，重抓一次 baseline：
                    # 这样确保弹出面板里所有静态 UI 文字（"开始异步全流程生成"、
                    # "情绪爽文 · 公开(330次调用)" 等）全部算入 before_text，不会被
                    # 误判成 AI 输出。
                    await asyncio.sleep(1.0)
                    try:
                        before_text = await page.evaluate("() => document.body.innerText || ''")
                    except Exception:
                        pass
                else:
                    log.info("[demo] 次级按钮点击失败，按 pass 1 结果继续")
            else:
                log.info(
                    "[demo] 没有出现新的次级提交按钮（最高分=%s），按 pass 1 结果继续等输出",
                    secondary_scored[0][0] if secondary_scored else 0,
                )

    # 5) 等待 wait_seconds，每 2 秒抓一次 body 内容。
    #    采用"出现 + 稳定"两阶段判定：
    #    - 先等到出现明显新增（after - before >= min_growth）
    #    - 然后再观察 4 秒，等内容不再涨（连续两次抓取增量 < 5 字符）才停
    #    这样能兼容"几秒内一口气出完"和"流式逐字追加"两种生成节奏。
    waited = 0.0
    after_text = before_text
    appeared = False
    stable_rounds = 0
    last_len = len(before_text)
    while waited < wait_seconds:
        await asyncio.sleep(2.0)
        waited += 2.0
        try:
            after_text = await page.evaluate("() => document.body.innerText || ''")
        except Exception:
            break
        cur_len = len(after_text)
        if not appeared:
            if cur_len - len(before_text) >= min_growth:
                appeared = True
                last_len = cur_len
                log.info(
                    "[demo] 检测到新增输出（%d 字符），等待稳定…",
                    cur_len - len(before_text),
                )
        else:
            if cur_len - last_len < 5:
                stable_rounds += 1
                if stable_rounds >= 2:
                    break
            else:
                stable_rounds = 0
            last_len = cur_len

    # 多段提交的按钮全部拼起来传给上游，便于日志/LLM 看到真实触发链
    submit_button_label = " -> ".join(submit_labels)

    # 6) 计算 diff，简单做法：找最长且未在 before_text 中出现的连续段落
    output = _extract_new_block(before_text, after_text)
    if not output:
        log.warning(
            "[demo] 提交后 %.0fs 内未检测到明显新增输出（可能仍在加载或被前端拦截）", waited
        )
        emit("demo_no_output", {"waited": waited, "submit_buttons": submit_labels})
        return {
            "input": safe_text,
            "output": "",
            "url": page.url,
            "submit_button": submit_button_label,
            "submit_buttons": submit_labels,
        }

    log.info("[demo] 抓到输出（约 %d 字符）：%s", len(output), output[:200].replace("\n", " | "))
    emit(
        "demo_done",
        {
            "input": safe_text,
            "output_preview": output[:200],
            "url": page.url,
            "submit_buttons": submit_labels,
        },
    )
    return {
        "input": safe_text,
        "output": output[:2000],
        "url": page.url,
        "submit_button": submit_button_label,
        "submit_buttons": submit_labels,
    }


_UI_NOISE_PATTERNS: list[re.Pattern] = [
    re.compile(r"^\d+\s*次调用$"),
    re.compile(r"^\d+\s*次$"),
    re.compile(r"剩余\s*\d+"),
    re.compile(r"^积分[:：]?\s*\d+"),
    re.compile(r"^\d+\s*积分$"),
    re.compile(r"^[¥￥$]\s*\d"),
    re.compile(r"^[\d\s.,/·-]+$"),  # 纯数字/分隔符行（计数器/版本号/价格）
    re.compile(r"^(登录|注册|退出|登出|sign\s*in|log\s*in)$", re.IGNORECASE),
]


def _is_ui_noise(line: str) -> bool:
    """判断一行是不是典型的 UI 元素噪音（计数器、积分、价格、导航按钮文字）。

    被判定为噪音的行不会进入"新增输出"的 diff 结果。
    """

    for pat in _UI_NOISE_PATTERNS:
        if pat.search(line):
            return True
    return False


def _extract_new_block(before: str, after: str) -> str:
    """从 after 里提取 before 中没有的、最长的连续字符块。

    不做语义对齐，只是字符层面的简易 diff：把 after 拆成段，挑出每段去除 before 后剩下的部分，
    拼起来按长度截断。

    过滤策略：
    - 单行 < 6 字符：跳过（标签/按钮文字）
    - 单行被识别为 UI 噪音（"337次调用"、"剩余 29"、纯数字 等）：跳过
    - 最终拼起来如果剔除空白后 < 80 字符，认为整体只是 UI 抖动，返回空串
      （避免页面计数器变化被误判为 AI 输出）
    """

    if not after:
        return ""
    if not before:
        return after.strip()[:2000]

    before_lines = {ln.strip() for ln in before.splitlines() if ln.strip()}
    new_lines: list[str] = []
    for ln in after.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s in before_lines:
            continue
        if len(s) < 6:
            continue
        if _is_ui_noise(s):
            continue
        new_lines.append(s)

    joined = "\n".join(new_lines)
    if len(re.sub(r"\s+", "", joined)) < 80:
        return ""
    return joined


async def fetch_snapshot(
    page: Page, url: str, wait_ms: int
) -> tuple[Optional[PageSnapshot], list[PageSnapshot]]:
    """打开一个 URL，返回 (主快照, 该页面切分出来的 section 子快照列表)。

    失败时主快照为 None；section 子快照可能为空列表（页面没有可识别 section）。
    """

    final_url = await safe_goto(page, url, wait_ms=wait_ms)
    if not final_url:
        return None, []
    try:
        html = await page.content()
    except Exception as exc:
        print(f"  [warn] 读取 {url} 内容失败: {exc}")
        return None, []
    main = extract_snapshot(html, final_url)
    sections = extract_sections(html, final_url)
    return main, sections


async def explore(
    page: Page,
    start_url: str,
    max_pages: int = 12,
    page_wait_ms: int = 2500,
    same_site_only: bool = True,
    login_wait_seconds: float = 300.0,
    login_log: Optional[list[dict]] = None,
    on_event: Optional[EventCallback] = None,
    login_resolver: Optional[LoginResolver] = None,
    on_snapshots_changed: Optional[Callable[[list[PageSnapshot]], None]] = None,
    try_demo: bool = False,
    demo_text: str = "你好，请用一句话介绍你自己。",
    demo_results: Optional[list[dict]] = None,
    vision_base_url: str = "",
    vision_api_key: str = "",
    vision_model: str = "",
) -> list[PageSnapshot]:
    """从 start_url 开始按价值优先级探索站内页面。

    返回访问到的所有页面的快照列表（首页一定是第 0 个）。

    扩展点：
    - ``on_event``: 关键节点的事件回调（GUI 用来实时刷新界面）
    - ``login_resolver``: 自定义登录等待逻辑（GUI 用来等用户点按钮）
    - ``on_snapshots_changed``: 每抓到新快照后被调用（GUI 用来跑增量启发式整合）
    """

    emit = on_event or _noop_emit

    print(f"[*] 开始探索: {start_url}")
    print(f"    最多访问 {max_pages} 个页面")
    emit("explore_start", {"url": start_url, "max_pages": max_pages})

    visited: set[str] = set()
    queue: list[Candidate] = [Candidate(url=start_url, score=999, label="(首页)")]
    snapshots: list[PageSnapshot] = []
    cta_attempted = False  # 整个探索过程只尝试点一次主 CTA
    # 试用尝试状态：成功完成（不管 output 是否抓到）后置 True，不再尝试；
    # 没找到输入框/按钮等则保持 False，允许下一个页面再试一次。
    demo_done: list[bool] = [False]  # 用 list 包一层，方便嵌套函数里修改

    def _record_login(url: str, trigger: str, reasons: list[str]) -> None:
        if login_log is not None:
            login_log.append({"url": url, "trigger": trigger, "reasons": list(reasons)})
        emit("login_required", {"trigger": trigger, "url": url, "reasons": list(reasons)})

    async def _maybe_run_demo() -> bool:
        """在当前 page 上**机会性**地尝试一次主功能试用。

        语义：
        - 如果没启用试用 / 已经成功试过 → 直接返回 False，不动手；
        - 当前在登录/注册/支付类 URL → 跳过；
        - 调用 :func:`try_demo_main_feature`：
          - 返回 None（找不到输入框/按钮等）→ 不算用过，本次返回 False，
            等下一个页面再试；
          - 返回 dict → 视为已用过（无论 output 是否为空，避免反复点提交按钮
            产生额外消耗），后续不再重试。
        """

        if not try_demo or demo_done[0]:
            return False
        cur_url = (page.url or "").lower()
        if any(k in cur_url for k in _DEMO_SKIP_URL_KEYWORDS):
            log.info("[demo] 当前在登录/支付类页面 %s，跳过试用", page.url)
            emit("demo_skipped", {"reason": "login_or_pay_url", "url": page.url})
            return False
        log.info("[demo] 在当前页面尝试试用主功能: %s", page.url)
        try:
            demo_res = await try_demo_main_feature(
                page,
                demo_text=demo_text,
                emit=emit,
                vision_base_url=vision_base_url,
                vision_api_key=vision_api_key,
                vision_model=vision_model,
            )
        except Exception:
            log.exception("[demo] 试用过程异常")
            return False
        if demo_res is None:
            # 这个页面上没找到可用的输入框/按钮 —— 下次进入新页面再试
            log.info("[demo] 当前页面无可用输入入口，保留下次试用机会")
            return False
        # 已经发生过一次"输入 + 点击提交"，置标志位避免反复消耗
        demo_done[0] = True
        if demo_results is not None:
            demo_results.append(demo_res)
        # 把当前页加进 visited，避免主循环下一轮重复访问同一 URL
        if page.url:
            visited.add(page.url)
            # 同时去掉队列里的同 URL 候选
            queue[:] = [c for c in queue if c.url != page.url]
        # 抓一份"试用后"的快照（页面上现在多了 AI 的回答）。
        # 不能用 fetch_snapshot —— 那会 goto 一次刷新页面，把刚生成的输出冲掉！
        # 直接读当前 DOM 即可。
        try:
            html_after = await page.content()
        except Exception:
            log.exception("[demo] 抓试用后 HTML 失败")
            html_after = ""
        if html_after:
            snap_after = extract_snapshot(html_after, page.url)
            sections_after = extract_sections(html_after, page.url)
            snap_after.title = f"[试用后] {snap_after.title}"
            snapshots.append(snap_after)
            emit(
                "page_snapshot",
                {"url": snap_after.url, "title": snap_after.title, "h1": snap_after.h1},
            )
            if sections_after:
                snapshots.extend(sections_after)
                emit(
                    "section_added",
                    {
                        "url": snap_after.url,
                        "count": len(sections_after),
                        "anchors": [s.url.split("#")[-1] for s in sections_after],
                    },
                )
            if on_snapshots_changed is not None:
                try:
                    on_snapshots_changed(list(snapshots))
                except Exception:
                    log.exception("on_snapshots_changed 异常")
        return True

    # 注意：max_pages 衡量"真实 goto 过的页面数"（= 已访问 URL 数 = len(visited)），
    # 不计入从首页 HTML 切出来的 anchor sections —— 后者只是同一页的虚拟切片，
    # 没有额外网络成本。SPA 站点经常把首页切出 5+ 个 sections，如果算进配额，
    # 配额一下就被首页用光，footer 里的真子页根本没机会访问。
    while queue and len(visited) < max_pages:
        queue.sort(key=lambda c: c.score, reverse=True)
        cur = queue.pop(0)
        if cur.url in visited:
            continue
        visited.add(cur.url)

        idx = len(visited)
        print(f"\n[{idx}/{max_pages}] 访问 (score={cur.score}) {cur.label!r} -> {cur.url}")
        emit(
            "visit_page",
            {"index": idx, "total": max_pages, "url": cur.url, "score": cur.score, "label": cur.label},
        )

        snap, sections = await fetch_snapshot(page, cur.url, wait_ms=page_wait_ms)
        if snap is None:
            continue

        # 登录拦截检测
        det = await detect_login_wall(page)
        if det.is_login_required:
            print("    [!] 触发登录拦截:")
            for r in det.reasons:
                print(f"        - {r}")
            _record_login(page.url, "page_visit", det.reasons)
            await wait_for_user_login(
                page,
                original_url=cur.url,
                timeout_seconds=login_wait_seconds,
                resolver=login_resolver,
                reasons=det.reasons,
            )
            emit("login_resolved", {"url": page.url})
            # 关键修复：登录完后前端会自动 redirect 到真实功能页（比如
            # /login?redirect=article-flow → /article-flow）。要跟着落点抓，
            # 而不是回到登录页再抓一遍。
            landed_url = page.url or cur.url
            target = landed_url
            if landed_url and any(
                k in landed_url.lower() for k in ("/login", "/signin", "/sign-in")
            ):
                # 还停留在登录页 → 退回 cur.url 让 safe_goto 触发前端的 redirect
                target = cur.url
            log.info("登录后落点: %s（原 cur.url=%s）", landed_url, cur.url)
            print(f"    [login] 登录后落点: {landed_url}")
            snap, sections = await fetch_snapshot(page, target, wait_ms=page_wait_ms)
            if snap is None:
                continue
            # 落点也算访问过，避免下一轮再 goto 同一个 URL
            visited.add(target)
            if page.url and page.url != target:
                visited.add(page.url)

        snapshots.append(snap)
        print(f"    标题: {snap.title[:80]}")
        if snap.h1:
            print(f"    H1:   {snap.h1[:80]}")
        emit("page_snapshot", {"url": snap.url, "title": snap.title, "h1": snap.h1})

        if sections:
            anchors = [s.url.split('#')[-1] for s in sections]
            print(f"    + 切出 {len(sections)} 个 section: " + ", ".join(anchors[:6]))
            snapshots.extend(sections)
            emit("section_added", {"url": snap.url, "count": len(sections), "anchors": anchors})

        if on_snapshots_changed is not None:
            try:
                on_snapshots_changed(list(snapshots))
            except Exception as exc:
                print(f"    [warn] on_snapshots_changed 异常: {exc}")

        # 在起始页面抓完后尝试点击主 CTA（之后无论是否跳转，都会进入下面的"机会性试用"）
        if not cta_attempted and cur.url == start_url:
            cta_attempted = True
            cta_url = await try_click_primary_cta(page, emit=emit)
            if cta_url:
                det = await detect_login_wall(page)
                if det.is_login_required:
                    print("    [!] CTA 后触发登录拦截:")
                    for r in det.reasons:
                        print(f"        - {r}")
                    _record_login(page.url, "primary_cta_click", det.reasons)
                    await wait_for_user_login(
                        page,
                        original_url=cta_url,
                        timeout_seconds=login_wait_seconds,
                        resolver=login_resolver,
                        reasons=det.reasons,
                    )
                    emit("login_resolved", {"url": page.url})
                if cta_url != start_url and cta_url not in visited:
                    queue.insert(0, Candidate(url=cta_url, score=200, label="(CTA 入口)"))

        # **机会性试用**：不论 CTA 是否跳转、不论是不是起始页，
        # 只要现在停留的 page 上能找到大输入框 + 提交按钮，就试一次。
        # `_maybe_run_demo` 内部带有"已成功则不再重试"保护。
        await _maybe_run_demo()

        # 扩充候选队列
        new_candidates = pick_candidates(
            snap,
            base_url=start_url,
            visited=visited.union({c.url for c in queue}),
            same_site_only=same_site_only,
        )
        if new_candidates:
            top = ", ".join(f"{c.score}:{c.label[:12]}" for c in new_candidates[:5])
            print(f"    新增候选({len(new_candidates)}): {top}")
            emit("new_candidates", {"count": len(new_candidates), "top": top})
            queue.extend(new_candidates)
        else:
            # 一个候选都没加进去 —— 可能是页面只有 header 链接 / 全被过滤了。
            # 打印一下 nav_links 数量与几个最高分链接，方便诊断 SPA 渲染时序问题。
            sample = []
            for txt, href in snap.nav_links[:6]:
                s = score_link(txt, href)
                sample.append(f"{s}:{(txt or '')[:14]}={href[:60]}")
            print(
                f"    无新增候选 (nav_links 共 {len(snap.nav_links)} 个): "
                + ("; ".join(sample) if sample else "(空)")
            )

    print(f"\n[*] 探索结束，共访问 {len(snapshots)} 个快照（含 section）。")
    emit("explore_done", {"snapshots_count": len(snapshots)})
    return snapshots
