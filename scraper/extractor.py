"""信息提取层：把单个页面的 HTML 转成轻量级结构化数据。

完全通用，不针对任何站点：靠 meta/og/JSON-LD、语义化标签和正文清洗。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, asdict
from typing import Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup


@dataclass
class PageSnapshot:
    """单个页面的轻量级快照（喂给后续整合/LLM）。"""

    url: str
    title: str = ""
    meta_description: str = ""
    og_site_name: str = ""
    og_title: str = ""
    og_description: str = ""
    og_image: str = ""
    favicon: str = ""
    h1: str = ""
    headings: list[str] = field(default_factory=list)
    visible_text: str = ""
    jsonld: list[dict] = field(default_factory=list)
    candidate_logos: list[str] = field(default_factory=list)
    footer_text: str = ""
    nav_links: list[tuple[str, str]] = field(default_factory=list)  # [(text, href)]

    def to_dict(self) -> dict:
        return asdict(self)


_WHITESPACE_RE = re.compile(r"[ \t\u00a0]+")
_NEWLINE_RE = re.compile(r"\n{3,}")


def _clean_text(text: str) -> str:
    text = text.replace("\r", "\n")
    text = _WHITESPACE_RE.sub(" ", text)
    text = _NEWLINE_RE.sub("\n\n", text)
    return text.strip()


def _abs_url(base: str, href: Optional[str]) -> str:
    if not href:
        return ""
    try:
        return urljoin(base, href)
    except Exception:
        return ""


def _first_nonempty(*values: Optional[str]) -> str:
    for v in values:
        if v and v.strip():
            return v.strip()
    return ""


def _extract_jsonld(soup: BeautifulSoup) -> list[dict]:
    out: list[dict] = []
    for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(tag.string or "{}")
        except Exception:
            continue
        if isinstance(data, list):
            out.extend(d for d in data if isinstance(d, dict))
        elif isinstance(data, dict):
            out.append(data)
    return out


def _extract_candidate_logos(soup: BeautifulSoup, base_url: str) -> list[str]:
    """收集所有可能是 logo 的图片 URL。LLM 会从里面挑最像的。"""

    urls: list[str] = []

    # 1) og:image / twitter:image
    for prop in ("og:image", "twitter:image"):
        tag = soup.find("meta", attrs={"property": prop}) or soup.find(
            "meta", attrs={"name": prop}
        )
        if tag and tag.get("content"):
            urls.append(_abs_url(base_url, tag["content"]))

    # 2) <link rel="icon|apple-touch-icon|mask-icon|shortcut icon">
    for link in soup.find_all("link", rel=True):
        rel = " ".join(link.get("rel") or []).lower()
        if any(k in rel for k in ("icon", "apple-touch-icon", "mask-icon")):
            href = link.get("href")
            if href:
                urls.append(_abs_url(base_url, href))

    # 3) header / nav 区域里的 <img> 标签，alt 中含 logo / 站点名的最优先
    nav_areas = soup.find_all(["header", "nav"])
    for area in nav_areas:
        for img in area.find_all("img"):
            src = img.get("src") or img.get("data-src")
            alt = (img.get("alt") or "").lower()
            cls = " ".join(img.get("class") or []).lower()
            if not src:
                continue
            abs_src = _abs_url(base_url, src)
            score_keywords = ("logo", "brand", "icon")
            if any(k in alt for k in score_keywords) or any(k in cls for k in score_keywords):
                urls.insert(0, abs_src)
            else:
                urls.append(abs_src)

    # 4) 兜底：所有 class/id 包含 logo 的 img
    for img in soup.find_all("img"):
        cls = " ".join(img.get("class") or []).lower()
        ident = (img.get("id") or "").lower()
        if "logo" in cls or "logo" in ident:
            src = img.get("src") or img.get("data-src")
            if src:
                urls.append(_abs_url(base_url, src))

    # 去重保序
    seen = set()
    deduped: list[str] = []
    for u in urls:
        if u and u not in seen:
            seen.add(u)
            deduped.append(u)
    return deduped[:10]


def _extract_nav_links(soup: BeautifulSoup, base_url: str) -> list[tuple[str, str]]:
    """从 header / nav / footer 区域抓导航链接（用于探索调度）。

    关键：必须包含 ``<footer>``。很多 AI SaaS 站点把"定价 / About credits / FAQ /
    Privacy / Terms"这种调研价值最高的链接全部塞在 footer 里，header 只放
    "Explore / Create / Sign in"这类工作流入口。漏扫 footer 会直接导致
    pricing / is_free 字段抓不到。
    """

    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    nav_areas = soup.find_all(["header", "nav", "footer"])
    if not nav_areas:
        nav_areas = [soup]
    for area in nav_areas:
        for a in area.find_all("a", href=True):
            text = _clean_text(a.get_text(" ", strip=True))
            href = _abs_url(base_url, a["href"])
            if href and text:
                key = (text, href)
                if key in seen:
                    continue
                seen.add(key)
                out.append(key)
    return out


def _extract_visible_text(soup: BeautifulSoup, max_chars: int = 12000) -> str:
    """剥离 script/style，提取纯文本，并截断到 max_chars 字符。"""

    for tag in soup(["script", "style", "noscript", "template", "svg"]):
        tag.decompose()
    text = soup.get_text("\n", strip=True)
    text = _clean_text(text)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n...[已截断]"
    return text


def _extract_footer_text(soup: BeautifulSoup) -> str:
    footer = soup.find("footer")
    if not footer:
        return ""
    return _clean_text(footer.get_text("\n", strip=True))[:1500]


def extract_sections(html: str, url: str) -> list["PageSnapshot"]:
    """把单页面里的 ``<section>``/带 id 的大块拆成多个"虚拟子页面"。

    很多现代 SaaS 站点是 SPA：所有功能、定价、案例都在首页的不同 anchor 上，
    探索器看到的"链接"其实是 ``#features``/``#pricing`` 等。如果丢掉 hash，
    探索器就只能拿到一份首页。这里把每个 section 单独抽出来，URL 用
    ``<url>#<id>`` 区分，便于后续整合层把它们视作独立段落处理。
    """

    soup = BeautifulSoup(html, "lxml")

    candidates = []
    seen_ids: set[str] = set()
    # 只针对 <section> 用更宽松的下限，避免 CTA banner 类短 section 被丢掉；
    # 对其它块（div/main/article）保持较高下限，防止把空菜单按钮、占位 div 吞进来。
    for tag in soup.find_all(["section", "div", "main", "article"]):
        anchor_id = tag.get("id") or ""
        if not anchor_id or anchor_id in seen_ids:
            continue
        text = tag.get_text("\n", strip=True)
        min_len = 25 if tag.name == "section" else 60
        if len(text) < min_len or len(text) > 8000:
            continue
        seen_ids.add(anchor_id)
        candidates.append((anchor_id, tag, text))

    out: list[PageSnapshot] = []
    for anchor_id, tag, _full_text in candidates:
        section_url = f"{url}#{anchor_id}"
        local_html = str(tag)
        sub_soup = BeautifulSoup(local_html, "lxml")
        for x in sub_soup(["script", "style", "noscript", "template", "svg"]):
            x.decompose()
        visible_text = _clean_text(sub_soup.get_text("\n", strip=True))[:4000]
        headings = [
            _clean_text(h.get_text(" ", strip=True))
            for h in sub_soup.find_all(["h1", "h2", "h3", "h4"])
            if h.get_text(strip=True)
        ][:20]
        h1 = headings[0] if headings else ""
        title = f"section#{anchor_id}"
        out.append(
            PageSnapshot(
                url=section_url,
                title=title,
                h1=h1,
                headings=headings,
                visible_text=visible_text,
            )
        )
    return out


def extract_snapshot(html: str, url: str) -> PageSnapshot:
    """对一个页面的 HTML 提取所有我们关心的轻量级字段。"""

    soup = BeautifulSoup(html, "lxml")

    title = (soup.title.string.strip() if soup.title and soup.title.string else "")

    def meta(name: str, prop: bool = False) -> str:
        attrs = {"property": name} if prop else {"name": name}
        tag = soup.find("meta", attrs=attrs)
        return (tag.get("content") or "").strip() if tag else ""

    snap = PageSnapshot(
        url=url,
        title=title,
        meta_description=meta("description"),
        og_site_name=meta("og:site_name", prop=True),
        og_title=meta("og:title", prop=True),
        og_description=meta("og:description", prop=True),
        og_image=_abs_url(url, meta("og:image", prop=True)),
        favicon="",
        h1=_clean_text(soup.h1.get_text(" ", strip=True)) if soup.h1 else "",
        headings=[
            _clean_text(h.get_text(" ", strip=True))
            for h in soup.find_all(["h1", "h2", "h3"])
            if h.get_text(strip=True)
        ][:30],
        visible_text=_extract_visible_text(soup),
        jsonld=_extract_jsonld(soup),
        candidate_logos=_extract_candidate_logos(soup, url),
        footer_text=_extract_footer_text(soup),
        nav_links=_extract_nav_links(soup, url),
    )

    # favicon 单独抽一下，前面已经合并进 candidate_logos，这里再单挑一个明确的
    for link in soup.find_all("link", rel=True):
        rel = " ".join(link.get("rel") or []).lower()
        if "icon" in rel:
            href = link.get("href")
            if href:
                snap.favicon = _abs_url(url, href)
                break

    return snap


def heuristic_basics(snapshots: list[PageSnapshot], start_url: str) -> dict:
    """没有 LLM 时的兜底：纯启发式抽出基础字段。

    准确性不如 LLM，但能保证程序总有可返回的结果。
    """

    home = snapshots[0] if snapshots else None
    parsed = urlparse(start_url)
    site_host = parsed.netloc

    name = ""
    if home:
        name = _first_nonempty(home.og_site_name, home.og_title.split("|")[0].split("-")[0], home.title.split("|")[0].split("-")[0])
    if not name:
        name = site_host

    logo_url = ""
    if home:
        # 优先选明确像 logo 的（已在 candidate_logos 排序中靠前）
        logo_url = _first_nonempty(*home.candidate_logos, home.og_image, home.favicon)

    tagline = ""
    if home:
        tagline = _first_nonempty(home.meta_description, home.og_description)
        # 取第一句作为 slogan
        if tagline:
            tagline = re.split(r"[。！？!?\n]", tagline, 1)[0].strip()

    description_parts: list[str] = []
    if home and home.meta_description:
        description_parts.append(home.meta_description)
    if home and home.visible_text:
        description_parts.append(home.visible_text[:1500])
    description = "\n\n".join(p for p in description_parts if p).strip()

    # 开发商：从 footer 提取 © xxx
    developer = ""
    for snap in snapshots:
        m = re.search(r"©\s*\d{0,4}\s*([\w\u4e00-\u9fa5 .,&\-]+)", snap.footer_text or "")
        if m:
            developer = m.group(1).strip().split("All Rights Reserved")[0].strip()
            if developer:
                break

    # 定价：找含 pricing/价格/费用/商业化 的页面或 section
    pricing_info = ""
    is_free: Optional[bool] = None
    pricing_keywords_url = (
        "pricing", "price", "plan", "subscribe", "business",
        "credit", "credits", "wallet", "billing", "topup", "recharge",
    )
    pricing_keywords_text = (
        "价格", "定价", "套餐", "pricing", "plans", "商业化", "收费", "会员",
        "积分", "充值", "余额", "钱包", "credit",
    )
    for snap in snapshots:
        url_l = snap.url.lower()
        title_l = (snap.title or "").lower()
        h1_l = (snap.h1 or "").lower()
        if (
            any(k in url_l for k in pricing_keywords_url)
            or any(k in title_l for k in pricing_keywords_text)
            or any(k in h1_l for k in pricing_keywords_text)
        ):
            pricing_info = snap.visible_text[:2000]
            text_l = snap.visible_text.lower()
            if "free" in text_l or "免费" in snap.visible_text:
                is_free = True
            elif re.search(r"[¥$￥]\s*0\b|\b0\s*元\b|免费版|free\s+tier|free\s+plan", snap.visible_text, re.IGNORECASE):
                is_free = True
            break

    # 积分制 / 付费墙线索（跨所有快照扫一遍）：
    #   - 看到"剩余 N 积分 / N credits remaining" → 这是一个用了多少积分还差多少的"使用面板"，说明积分制
    #   - 看到"充值 / 购买积分 / recharge / top up" → 必须付费才能继续用
    # 这两类信息要追加到 pricing_info（即便已经从 pricing 页拿到内容也要补），
    # 并且强势把 is_free 修正为 False（积分制本质是付费墙的一种）。
    credit_hits: list[str] = []
    credit_paywall_re = re.compile(
        r"(?:剩余|余额|当前)?\s*(\d+)\s*(?:积分|credits?)"
        r"|(\d+)\s*(?:积分|credits?)\s*(?:剩余|余额|可用|remaining|left)"
        r"|充值|购买积分|开通(?:会员|VIP)|续费|recharge|top.?up",
        re.IGNORECASE,
    )
    for snap in snapshots:
        text = (snap.title or "") + "\n" + (snap.h1 or "") + "\n" + (snap.visible_text or "")
        for m in credit_paywall_re.finditer(text):
            credit_hits.append(m.group(0))
        if len(credit_hits) >= 8:
            break
    if credit_hits:
        uniq = []
        seen = set()
        for h in credit_hits:
            k = h.strip()
            if k and k not in seen:
                seen.add(k)
                uniq.append(k)
        credit_note = "积分制/付费墙线索: " + " | ".join(uniq[:8])
        if pricing_info:
            pricing_info = pricing_info + "\n\n" + credit_note
        else:
            pricing_info = credit_note
        # 有任何"充值/购买积分/开通会员"字样 → 100% 付费墙
        # 单纯只有"剩余 N 积分"也强烈暗示积分制，is_free 给 False
        is_free = False

    # 子能力：
    # 1) 优先从 "section" 类快照（URL 含 '#'）的 H1 抽——这通常是 SPA 首页里
    #    "功能区块"的标题，最不容易混入新闻文章。
    # 2) 如果还不够，再从首页（snapshots[0]）的 H2 里挑短而具体的补。
    sub_capbility_list: list[dict] = []
    seen_caps: set[str] = set()
    cap_blacklist = re.compile(
        r"^(?:登录|注册|首页|联系|关注|开始|立即|更多|点击|查看|关于|关于我们|article)$",
        re.IGNORECASE,
    )

    def _try_add(h: str, descript: str = "") -> None:
        h = h.strip()
        if not h or len(h) > 18 or len(h) < 2:
            return
        if cap_blacklist.match(h):
            return
        if h in seen_caps:
            return
        seen_caps.add(h)
        sub_capbility_list.append({"capbility": h, "descript": descript})

    # pass 1: section 快照
    for snap in snapshots:
        if "#" not in snap.url:
            continue
        # section 的 h1 优先
        if snap.h1:
            _try_add(snap.h1, snap.visible_text[:80])
        # 再从 section 的 H2 里加（限制每个 section 最多再抽 2 条）
        added_in_section = 0
        for heading in snap.headings[1:8]:
            if added_in_section >= 2:
                break
            before = len(sub_capbility_list)
            _try_add(heading)
            if len(sub_capbility_list) > before:
                added_in_section += 1
        if len(sub_capbility_list) >= 8:
            break

    # pass 2: 如果一个都没拿到（没 section 切片），退回首页的 H2/H3，
    # 但只取前 10 个，避免后面的文章列表渗进来。
    if not sub_capbility_list and home:
        # 跳过 H1（通常是站点 slogan），从 H2 开始
        for heading in home.headings[1:10]:
            _try_add(heading)
            if len(sub_capbility_list) >= 6:
                break

    sub_capbility_list = sub_capbility_list[:8]

    return {
        "name": name,
        "logo_url": logo_url,
        "tagline": tagline,
        "description": description,
        "developer": developer,
        "is_free": is_free,
        "pricing_info": pricing_info,
        "sub_capbility_list": sub_capbility_list,
        "usability_score": None,
        "usability_describe": "未启用 LLM，无法生成评分。",
        "effect_score": None,
        "effect_describe": "未启用 LLM，无法生成评分。",
        "price_score": None,
        "price_describe": "未启用 LLM，无法生成评分。",
    }
