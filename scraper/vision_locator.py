"""多模态视觉模型辅助识别"该点哪个按钮"。

这个模块解决一个具体问题：**单纯靠按钮文字/class 关键词启发式打分，容易在复杂前端上选错按钮**
（比如 laughchat 上 ↑ 是中转按钮、真正触发生成的是 "开始异步全流程生成"）。

工作流程：

1. ``annotate_buttons(page)``：在 DOM 里临时给所有可点击元素叠加红色边框 + 数字角标，
   同时返回 ``[{"id": 1, "tag": "BUTTON", "text": "↑", "cls": "send-btn", ...}, ...]``
   元素清单（id 与角标数字一致）。
2. ``page.screenshot(full_page=True)`` 拿到带标注的整页 PNG。
3. ``clear_annotations(page)``：移除注入的样式与角标。
4. ``call_vision_api(...)``：调用 OpenAI 兼容多模态接口，让模型返回 JSON
   ``{"submit_chain_ids": [12, 25], "input_box_id": 7, "reason": "..."}``。
5. 把 ID 映射成稳定指纹（``ButtonFingerprint`` / ``InputFingerprint``），存进
   ``~/.structaiweb/vision_cache.json``，按 ``host + path_prefix`` 做 key。
6. 后续相同站点访问：``load_plan(url)`` → ``find_buttons_by_fingerprints(...)``
   → 找到对应 idx → 顺序点击，跳过启发式。

设计上故意做了三个保护：

- **过滤付费按钮**：视觉模型若把"购买/充值"按钮识别成提交按钮，本模块会用
  ``CTA_PAY_PATTERN`` 再过一遍，命中就丢弃整个计划，回退到启发式。
- **指纹宽松匹配**：DOM 文本/class 可能略微变化（如计数器追加），用 contains 而非完全等于。
- **失效自动重建**：缓存里的指纹在当前 DOM 里匹配不到时，自动回退并触发新一轮视觉分析。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Optional
from urllib.parse import urlparse

import httpx


log = logging.getLogger("scraper.vision_locator")

# 训练时给到 GUI / CLI 的事件回调；签名跟 explorer.EventCallback 一致
EventCallback = Callable[[str, dict], None]


def _noop_emit(_kind: str, _payload: dict) -> None:
    pass


# ---- 缓存读写 ----------------------------------------------------------

def cache_path() -> Path:
    """``~/.structaiweb/vision_cache.json``。"""

    base = Path(os.path.expanduser("~")) / ".structaiweb"
    base.mkdir(parents=True, exist_ok=True)
    return base / "vision_cache.json"


def _load_raw_cache() -> dict:
    p = cache_path()
    if not p.exists():
        return {}
    try:
        with p.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        return data
    except Exception:
        log.exception("vision_cache.json 读取失败，按空缓存处理")
        return {}


def _save_raw_cache(data: dict) -> None:
    p = cache_path()
    try:
        tmp = p.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp.replace(p)
        try:
            os.chmod(p, 0o600)
        except Exception:
            pass
    except Exception:
        log.exception("vision_cache.json 写入失败")


# ---- 指纹与计划数据结构 ------------------------------------------------

@dataclass
class ButtonFingerprint:
    """一个按钮的稳定指纹。

    **判别字段**（参与 matches 匹配）：
    - tag / text_eq / text_contains / cls_contains / aria_contains —— 语义指纹
    - dom_idx —— "位置指纹"，标注时的 querySelectorAll 全局索引

    匹配规则：当 dom_idx + tag 命中视为高置信；其它情况靠语义条件"全部非空命中"。

    **调研字段**（不参与 matches，仅供未来其它爬虫工具使用）：
    - 一组完整的 HTML 属性：elem_id / name / role / href / type / value / placeholder
    - 完整文本：text_full / aria_full / title_full / cls_full
    - data-* 属性字典：data_attrs
    - 位置 + 大小：bbox = {left, top, width, height}
    - 一个能直接 querySelector 用的 css_selector
    - outerHTML 的前 500 字符
    - 视觉模型给的人类语义：description / semantic_role

    这些"调研字段"在 ``_make_button_fingerprint`` 里从 buttons_meta 里复制过来，
    确保每次视觉分析时把页面上能识别到的所有静态信息一次性都序列化到 cache JSON 里。
    """

    # ---- 参与匹配的字段（旧版兼容；matches 行为不变） ----
    tag: str = ""
    text_eq: str = ""           # innerText 完全等于（短文本/图标用，如 "↑"）
    text_contains: str = ""     # innerText 包含（长按钮文本用，如 "开始异步全流程生成"）
    cls_contains: str = ""      # className 包含（"send-btn"、"primary"）
    aria_contains: str = ""     # aria-label 包含
    dom_idx: int = -1           # 标注时的 querySelectorAll 全局索引（位置兜底）
    note: str = ""              # 视觉模型给的解释（整体 reason 片段），仅用于日志/调试

    # ---- 不参与匹配的"调研字段"（保存供以后用） ----
    elem_id: str = ""           # <button id="...">、<a id="...">
    name: str = ""              # <input name="...">
    role: str = ""              # role 属性（如 "button" / "menuitem"）
    href: str = ""              # <a href="...">
    type: str = ""              # <button type="submit"> / <input type="text">
    value: str = ""             # input.value
    placeholder: str = ""       # input/textarea 的 placeholder
    data_attrs: dict = field(default_factory=dict)  # 所有 data-* 属性
    cls_full: str = ""          # 完整 className（不截断到 cls_contains 的关键 token）
    text_full: str = ""         # 完整 innerText
    aria_full: str = ""         # 完整 aria-label
    title_full: str = ""        # 完整 title
    bbox: dict = field(default_factory=dict)  # {left, top, width, height}
    css_selector: str = ""      # 一个可用的 CSS 选择器（id / data-testid / nth-of-type 路径）
    outer_html_excerpt: str = "" # outerHTML 摘要（前 500 字符）
    description: str = ""       # 视觉模型给"这个按钮"的简短中文描述
    semantic_role: str = ""     # 该按钮被识别成的角色（"submit" / "login" / "pricing" / ...）

    def _has_semantic_clue(self) -> bool:
        return bool(self.text_eq or self.text_contains or self.cls_contains or self.aria_contains)

    def matches(self, b: dict) -> bool:
        if self.tag and (b.get("tag") or "").upper() != self.tag.upper():
            return False

        # dom_idx 是最强的位置信号：当 querySelectorAll 顺序与 vision 标注时一致，
        # 同一 idx 必然是同一个按钮。所以一旦 dom_idx + tag 命中，就直接信任 —
        # 不去管语义条件（aria 文案、class hash 这些会随状态变化而动）。
        # 风险：DOM 重排时旧 idx 可能指向新元素，但此时下面的语义条件也会成立或失败，
        # 两边都可能漏检；DOM 重排是稀有事件，对单一 site 已知页面稳定。
        if self.dom_idx >= 0 and b.get("idx") == self.dom_idx:
            return True

        # dom_idx 不命中 → 必须靠语义条件"全部非空命中"才认为是同按钮
        text = (b.get("text") or "").strip()
        cls = (b.get("cls") or "").strip()
        aria = (b.get("aria") or "").strip()
        if self.text_eq and text != self.text_eq:
            return False
        if self.text_contains and self.text_contains not in text:
            return False
        if self.cls_contains and self.cls_contains not in cls:
            return False
        if self.aria_contains and self.aria_contains not in aria:
            return False
        # 必须至少一个非空判别条件才算有效（否则任何按钮都会被命中）
        return self._has_semantic_clue()


@dataclass
class InputFingerprint:
    # ---- 参与匹配的字段（旧版兼容） ----
    kind: str = ""              # textarea / editable / input
    placeholder_contains: str = ""

    # ---- 不参与匹配的"调研字段" ----
    elem_id: str = ""
    name: str = ""
    role: str = ""
    type: str = ""              # input.type（text / search / 空）
    placeholder_full: str = ""
    data_attrs: dict = field(default_factory=dict)
    cls_full: str = ""
    bbox: dict = field(default_factory=dict)
    css_selector: str = ""
    outer_html_excerpt: str = ""
    description: str = ""       # 模型对这个输入框的描述

    def matches(self, b: dict) -> bool:
        if self.kind and b.get("kind") != self.kind:
            return False
        ph = (b.get("placeholder") or "")
        if self.placeholder_contains and self.placeholder_contains not in ph:
            return False
        return True


def _fp_from_dict(item: dict) -> ButtonFingerprint:
    """容错地把 dict 还原成 ButtonFingerprint，缺字段用 dataclass 默认值兜底。

    思路：只把"dict 里有 + 是 ButtonFingerprint 字段"的 key 传给构造器，
    其它字段由 dataclass 的 default / default_factory 自然填充。这样既能
    兼容旧 cache（旧字段不含 data_attrs / bbox / css_selector / ... 这些
    新增字段）又能优雅地处理 default_factory（dict / list）类型字段。
    """

    allowed = set(ButtonFingerprint.__dataclass_fields__.keys())
    kwargs = {k: v for k, v in item.items() if k in allowed}
    return ButtonFingerprint(**kwargs)


def _ifp_from_dict(item: dict) -> InputFingerprint:
    """容错地把 dict 还原成 InputFingerprint，缺字段用 dataclass 默认值兜底。

    思路：只把"dict 里有 + 是 InputFingerprint 字段"的 key 传给构造器，
    其它字段由 dataclass 的默认值/default_factory 自然填充。
    """

    allowed = set(InputFingerprint.__dataclass_fields__.keys())
    kwargs = {k: v for k, v in item.items() if k in allowed}
    return InputFingerprint(**kwargs)


@dataclass
class VisionPlan:
    """针对某个 host+path 的"该点哪些按钮 / 这页有哪些元素"方案。

    `trained` / `samples` / `confidence` 是"高精度训练"模式留下的元数据：
    - trained=True 表示这条计划是通过显式训练（多次采样 + 投票）写入的，
      置信度高，普通爬取流程不应该在指纹匹配偶然失败时自动 forget 掉它。
    - samples 是参与投票的有效采样次数。
    - confidence 是赢家按钮链占有效采样的比例（1.0 = 全部一致）。

    `key_elements` 是"高精度训练"额外收集的、跟主功能无关但对调研有价值的关键元素，
    按角色分类（login / signup / pricing / faq / docs / profile / logout / settings /
    history / home / contact ...，详见 ``KEY_ELEMENT_ROLES``）。

    `all_elements` 是**整页元素地图**：本次视觉分析时标注过的所有按钮 + 输入框的
    完整指纹（含 HTML id / name / data-* / href / type / bbox / css_selector / outerHTML
    摘要等）。它不是被用于"点击哪个按钮"的决策，而是**给以后其它爬虫工具用的页面索引**——
    比如"找页面上所有 CTA"、"按 data-action 定位"等都可以从这份 JSON 里直接读到。

    `vision_raw_result` 保存模型本次返回的原始 JSON，便于后续诊断 / 复盘。

    旧 cache 不带新字段，from_dict 用默认值兜底，保持向后兼容。
    """

    submit_chain: list[ButtonFingerprint] = field(default_factory=list)
    input_box: Optional[InputFingerprint] = None
    updated_at: str = ""
    vision_model: str = ""
    page_url: str = ""
    trained: bool = False
    samples: int = 1
    confidence: float = 1.0
    key_elements: dict[str, list[ButtonFingerprint]] = field(default_factory=dict)
    # 完整的"页面元素地图"：本次视觉分析所有标注按钮 + 输入框的完整指纹
    all_elements: dict = field(default_factory=lambda: {"buttons": [], "inputs": []})
    # 模型返回的原始 JSON（裁切后），便于后续诊断
    vision_raw_result: Optional[dict] = None

    def to_dict(self) -> dict:
        return {
            "submit_chain": [asdict(f) for f in self.submit_chain],
            "input_box": asdict(self.input_box) if self.input_box else None,
            "updated_at": self.updated_at,
            "vision_model": self.vision_model,
            "page_url": self.page_url,
            "trained": self.trained,
            "samples": self.samples,
            "confidence": self.confidence,
            "key_elements": {
                role: [asdict(fp) for fp in fps]
                for role, fps in self.key_elements.items()
            },
            "all_elements": self.all_elements,
            "vision_raw_result": self.vision_raw_result,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "VisionPlan":
        chain = [_fp_from_dict(item) for item in (data.get("submit_chain") or []) if isinstance(item, dict)]
        input_box = None
        ib = data.get("input_box")
        if isinstance(ib, dict):
            input_box = _ifp_from_dict(ib)
        key_elements: dict[str, list[ButtonFingerprint]] = {}
        raw_keys = data.get("key_elements") or {}
        if isinstance(raw_keys, dict):
            for role, items in raw_keys.items():
                if not isinstance(role, str) or not isinstance(items, list):
                    continue
                fps = [_fp_from_dict(item) for item in items if isinstance(item, dict)]
                if fps:
                    key_elements[role] = fps
        all_elements = data.get("all_elements")
        if not isinstance(all_elements, dict):
            all_elements = {"buttons": [], "inputs": []}
        all_elements.setdefault("buttons", [])
        all_elements.setdefault("inputs", [])
        return cls(
            submit_chain=chain,
            input_box=input_box,
            updated_at=str(data.get("updated_at") or ""),
            vision_model=str(data.get("vision_model") or ""),
            page_url=str(data.get("page_url") or ""),
            trained=bool(data.get("trained", False)),
            samples=int(data.get("samples", 1) or 1),
            confidence=float(data.get("confidence", 1.0) or 1.0),
            key_elements=key_elements,
            all_elements=all_elements,
            vision_raw_result=data.get("vision_raw_result"),
        )


# ---- 缓存 key ----------------------------------------------------------

def _normalize_path(path: str) -> str:
    """简化路径成一个粗略的"页面类型 key"。

    /article-flow → /article-flow
    /article-flow/123 → /article-flow （只保留首段，避免每条详情都单独缓存）
    """

    if not path:
        return "/"
    parts = [p for p in path.split("/") if p]
    if not parts:
        return "/"
    return "/" + parts[0]


def cache_key(url: str) -> tuple[str, str]:
    """返回 (host, path_key)。两级 key 一起组成最终缓存路径。"""

    try:
        u = urlparse(url)
    except Exception:
        return "", ""
    host = (u.hostname or "").lower()
    return host, _normalize_path(u.path or "")


def load_plan(url: str) -> Optional[VisionPlan]:
    host, path = cache_key(url)
    if not host:
        return None
    data = _load_raw_cache()
    entry = (data.get(host) or {}).get(path)
    if not entry:
        return None
    try:
        return VisionPlan.from_dict(entry)
    except Exception:
        log.exception("vision_cache 中 %s%s 条目解析失败", host, path)
        return None


def save_plan(url: str, plan: VisionPlan) -> None:
    host, path = cache_key(url)
    if not host:
        return
    data = _load_raw_cache()
    if host not in data or not isinstance(data[host], dict):
        data[host] = {}
    plan.updated_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    plan.page_url = url
    data[host][path] = plan.to_dict()
    _save_raw_cache(data)
    log.info("vision_cache 已写入 %s%s (按钮链长度=%d)", host, path, len(plan.submit_chain))


def forget_plan(url: str) -> None:
    """显式失效该 URL 的缓存（用于"上次缓存对不上 DOM"的场景）。"""

    host, path = cache_key(url)
    if not host:
        return
    data = _load_raw_cache()
    if host in data and isinstance(data[host], dict) and path in data[host]:
        del data[host][path]
        if not data[host]:
            del data[host]
        _save_raw_cache(data)
        log.info("vision_cache 已清除 %s%s", host, path)


# ---- 截图标注 / 元素清单 ------------------------------------------------

_ANNOTATE_JS = r"""
() => {
    const STYLE_ID = '__sa_vision_style__';
    const TAG_CLASS = '__sa_vision_tag__';
    // 清除上次残留
    document.querySelectorAll('.' + TAG_CLASS).forEach(el => el.remove());
    const old = document.getElementById(STYLE_ID);
    if (old) old.remove();

    const style = document.createElement('style');
    style.id = STYLE_ID;
    style.textContent = `
        .__sa_vision_target__ {
            outline: 2px solid #ff2d2d !important;
            outline-offset: -2px !important;
            box-shadow: 0 0 0 1px #fff inset !important;
        }
        .__sa_vision_target_input__ {
            outline: 2px dashed #2da6ff !important;
            outline-offset: -2px !important;
        }
        .${'__sa_vision_tag__'} {
            position: absolute;
            z-index: 2147483647;
            background: #ff2d2d;
            color: #fff;
            font: bold 12px/14px Arial, sans-serif;
            padding: 1px 4px;
            border-radius: 3px;
            pointer-events: none;
            box-shadow: 0 1px 2px rgba(0,0,0,0.3);
        }
        .${'__sa_vision_tag__'}.input {
            background: #2da6ff;
        }
    `;
    document.head.appendChild(style);

    const visible = el => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width < 10 || r.height < 10) return false;
        const style = window.getComputedStyle(el);
        if (style.visibility === 'hidden' || style.display === 'none' || parseFloat(style.opacity || '1') < 0.1) return false;
        return true;
    };

    // ---- 通用工具：把一个元素上"对调研有用"的全部属性抽出来 ----
    // 这些字段都不会参与 matches 匹配；保存它们是为了将来其它爬虫工具能
    // 直接用 CSS selector / id / data-* / href 等定位到具体元素，
    // 而不必再开一次 vision 模型识别。
    function collectDataAttrs(el) {
        const out = {};
        // dataset 转成普通对象（dataset[key] 是 camelCase，HTML 里是 data-kebab-case）
        try {
            for (const k of Object.keys(el.dataset || {})) {
                const v = el.dataset[k];
                if (typeof v === 'string' && v.length <= 120) {
                    out[k] = v;
                }
            }
        } catch (e) { /* ignore */ }
        return out;
    }
    function cssEscapeIdent(s) {
        if (typeof CSS !== 'undefined' && CSS.escape) return CSS.escape(s);
        // fallback：只允许一段安全字符
        return String(s).replace(/[^a-zA-Z0-9_-]/g, c => '\\' + c);
    }
    // 构造一个尽量稳的 CSS selector：优先 #id；其次 [data-testid=...]；
    // 再退化到 tag + nth-child 路径（最多 4 层）。
    function buildSelector(el) {
        if (!el) return '';
        if (el.id) {
            try {
                if (document.querySelectorAll('#' + cssEscapeIdent(el.id)).length === 1) {
                    return '#' + cssEscapeIdent(el.id);
                }
            } catch (e) { /* ignore */ }
        }
        const testid = el.getAttribute('data-testid');
        if (testid) {
            try {
                const sel = '[data-testid="' + testid.replace(/"/g, '\\"') + '"]';
                if (document.querySelectorAll(sel).length === 1) return sel;
            } catch (e) { /* ignore */ }
        }
        // 兜底：tag:nth-of-type 路径
        const parts = [];
        let cur = el;
        for (let depth = 0; depth < 4 && cur && cur.nodeType === 1; depth++) {
            const tag = cur.tagName.toLowerCase();
            const parent = cur.parentNode;
            if (!parent || parent === document) {
                parts.unshift(tag);
                break;
            }
            // 同 tag 兄弟里的 nth
            const same = Array.prototype.filter.call(parent.children, c => c.tagName === cur.tagName);
            const nth = same.indexOf(cur) + 1;
            parts.unshift(tag + ':nth-of-type(' + nth + ')');
            cur = parent;
        }
        return parts.join(' > ');
    }
    function outerHtmlExcerpt(el, max) {
        try {
            const s = el.outerHTML || '';
            // outerHTML 可能上千字符（含子元素），截断只保留开头
            return s.length > max ? s.slice(0, max) + '…' : s;
        } catch (e) {
            return '';
        }
    }
    function richElementInfo(el) {
        const rect = el.getBoundingClientRect();
        return {
            elem_id: el.id || '',
            name: el.getAttribute('name') || '',
            role: el.getAttribute('role') || '',
            href: el.getAttribute('href') || '',
            type: el.getAttribute('type') || '',
            value: (typeof el.value === 'string') ? el.value.slice(0, 80) : '',
            placeholder: el.getAttribute('placeholder') || '',
            data_attrs: collectDataAttrs(el),
            cls_full: (el.className || '').toString().slice(0, 400),
            text_full: ((el.innerText || el.textContent || '') + '').trim().slice(0, 200),
            aria_full: (el.getAttribute('aria-label') || '').slice(0, 200),
            title_full: (el.title || '').slice(0, 200),
            bbox: {
                left: Math.round(rect.left),
                top: Math.round(rect.top),
                width: Math.round(rect.width),
                height: Math.round(rect.height),
            },
            css_selector: buildSelector(el),
            outer_html_excerpt: outerHtmlExcerpt(el, 500),
        };
    }

    const scrollX = window.pageXOffset || document.documentElement.scrollLeft || 0;
    const scrollY = window.pageYOffset || document.documentElement.scrollTop || 0;

    const buttons = [];
    let id = 0;
    document.querySelectorAll('a, button, [role="button"], .btn, .button, [type="submit"]').forEach((el, domIdx) => {
        if (!visible(el)) return;
        const text = (el.innerText || el.textContent || '').trim();
        if (text.length > 30) return; // 大段超链接段落跳过
        const aria = (el.getAttribute('aria-label') || '').trim();
        const title = (el.title || '').trim();
        const cls = (el.className || '').toString().trim();
        if (!text && !aria && !title && !cls) return;
        id += 1;
        el.classList.add('__sa_vision_target__');
        const r = el.getBoundingClientRect();
        const tag = document.createElement('div');
        tag.className = '__sa_vision_tag__';
        tag.textContent = String(id);
        tag.style.left = (r.left + scrollX) + 'px';
        tag.style.top = (r.top + scrollY) + 'px';
        document.body.appendChild(tag);
        const entry = {
            id: id,
            dom_idx: domIdx,
            tag: el.tagName,
            text: text.slice(0, 30),
            aria: aria.slice(0, 60),
            title: title.slice(0, 60),
            cls: cls.slice(0, 120),
        };
        // 把"调研用"的完整字段平铺进 entry，后端 Python 侧会全部保存
        Object.assign(entry, richElementInfo(el));
        buttons.push(entry);
    });

    // 输入框（用蓝色标注），ID 与按钮分开计数（前缀 I）
    const inputs = [];
    let iid = 0;
    function annotateInput(el, kind, idx) {
        iid += 1;
        el.classList.add('__sa_vision_target_input__');
        const r = el.getBoundingClientRect();
        const tag = document.createElement('div');
        tag.className = '__sa_vision_tag__ input';
        tag.textContent = 'I' + iid;
        tag.style.left = (r.left + scrollX) + 'px';
        tag.style.top = (r.top + scrollY) + 'px';
        document.body.appendChild(tag);
        const entry = {
            id: 'I' + iid,
            kind: kind,
            dom_idx: idx,
            placeholder: el.placeholder || '',
        };
        Object.assign(entry, richElementInfo(el));
        return entry;
    }
    document.querySelectorAll('textarea').forEach((el, idx) => {
        if (!visible(el)) return;
        inputs.push(annotateInput(el, 'textarea', idx));
    });
    document.querySelectorAll('[contenteditable="true"], [contenteditable=""]').forEach((el, idx) => {
        if (!visible(el)) return;
        inputs.push(annotateInput(el, 'editable', idx));
    });
    document.querySelectorAll('input[type="text"], input[type="search"], input:not([type])').forEach((el, idx) => {
        if (!visible(el)) return;
        inputs.push(annotateInput(el, 'input', idx));
    });

    return {buttons, inputs};
}
"""


_CLEAR_JS = r"""
() => {
    document.querySelectorAll('.__sa_vision_tag__').forEach(el => el.remove());
    document.querySelectorAll('.__sa_vision_target__').forEach(el => el.classList.remove('__sa_vision_target__'));
    document.querySelectorAll('.__sa_vision_target_input__').forEach(el => el.classList.remove('__sa_vision_target_input__'));
    const style = document.getElementById('__sa_vision_style__');
    if (style) style.remove();
}
"""


async def annotate_buttons(page) -> tuple[list[dict], list[dict]]:
    """给当前页面打上视觉编号。返回 (buttons, inputs) 清单。"""

    try:
        result = await page.evaluate(_ANNOTATE_JS)
    except Exception:
        log.exception("[vision] 注入标注失败")
        return [], []
    buttons = result.get("buttons") if isinstance(result, dict) else []
    inputs = result.get("inputs") if isinstance(result, dict) else []
    return list(buttons or []), list(inputs or [])


async def clear_annotations(page) -> None:
    try:
        await page.evaluate(_CLEAR_JS)
    except Exception:
        log.exception("[vision] 清除标注失败")


# ---- 调用视觉模型 -------------------------------------------------------

# 为了避免误把"购买/充值/支付"按钮当成提交按钮，这里和 explorer 的过滤口径保持一致。
_PAY_PATTERN = re.compile(
    r"(购买|充值|开通会员|开通\s*VIP|订阅|续费|付款|支付|立即购买|立即支付|"
    r"buy\s*now|subscribe|upgrade|checkout|pricing|plans|pay\s*now)",
    re.IGNORECASE,
)


_VISION_SYSTEM_PROMPT = """你是一个网页 UI 分析助手。用户会给你一张网页截图，截图里所有可点击元素都被叠加了红色边框和一个红色数字角标（如 "1"、"2" ...），所有输入框被叠加了蓝色虚线边框和蓝色角标（如 "I1"、"I2"）。你的任务：识别"用户要试用这个网站的主功能时，应该依次点击哪些按钮"和"应该把试用文本输入到哪个输入框"。

严格要求：
1. 只输出一个合法 JSON 对象，不要带 markdown 代码块。
2. 字段：
   - `input_box_id`: 应该输入文本的那个输入框的标号（如 "I1"），找不到给 null
   - `submit_chain_ids`: 一个整数数组，按点击顺序列出要点的按钮编号。如果一步即可（直接点一个按钮就开始生成），返回 1 个元素的数组；如果是两段式（先点 ↑ 提交，再点"开始生成"确认），返回 2 个；以此类推，最多 3 个。
   - `reason`: 简短说明（1~3 句中文）为什么选这些。
3. 强约束：
   - **不能选"购买/充值/支付/订阅/开通会员"等按钮**，哪怕它在视觉上很显眼，那是付费按钮，不是试用按钮。
   - 优先选靠近输入框、文本含"生成/发送/提交/开始"等动作词的按钮。
   - 如果页面看起来是登录页/支付页/纯展示页，把 `submit_chain_ids` 设为 []，并在 reason 里说明。
4. 如果不能确定，宁可少选也不要乱选。

示例输出：
{"input_box_id": "I1", "submit_chain_ids": [12, 25], "reason": "I1 是主输入框；先点 12 号 ↑ 提交想法，再点 25 号'开始异步全流程生成'触发生成。"}
"""


# 完整版 prompt：除了 submit_chain + input_box，额外要求模型按角色分类返回页面上所有
# "对调研有价值"的关键元素（登录、定价、FAQ、个人中心 ...）。仅在"高精度训练"模式
# 用，会让模型 token 消耗略增但识别到的信息一次到位，后续做任何分析都不用再瞎找。
KEY_ELEMENT_ROLES: list[tuple[str, str]] = [
    ("login", "登录入口（'登录' / 'Log in' / 'Sign in'）"),
    ("signup", "注册入口（'注册' / 'Sign up' / 'Register' / 'Get started free'）"),
    ("pricing", "定价 / 收费 / 积分中心 / credits 页面入口（'定价' / 'Pricing' / 'Plans' / "
                "'充值' / '积分中心' / 'Wallet' / 'About credits'）"),
    ("faq", "FAQ / 帮助中心 / 常见问题入口"),
    ("docs", "文档 / Documentation / API 参考"),
    ("profile", "已登录用户的个人中心 / 头像 / 'My profile' / 'My account'"),
    ("logout", "退出登录 / Sign out"),
    ("settings", "设置 / 偏好 / Settings"),
    ("history", "历史记录 / 我的作品 / My works / History"),
    ("home", "回到主页 / Home / Logo（首页链接）"),
    ("contact", "联系我们 / Contact / 反馈 / Feedback / Support"),
]


def _format_roles_for_prompt() -> str:
    return "\n".join(f"   - \"{role}\": {desc}" for role, desc in KEY_ELEMENT_ROLES)


_VISION_SYSTEM_PROMPT_TRAIN = """你是一个网页 UI 分析助手。
用户会给你一张网页截图，截图里：
- 所有可点击元素叠加了**红色边框 + 红色数字角标**（如 "1"、"2" ...）
- 所有输入框叠加了**蓝色虚线边框 + 蓝色角标**（如 "I1"、"I2" ...）

任务：一次性识别**所有对网站调研有用的关键元素**，按角色分类返回它们的标号，
并为每个被你点名的按钮/输入框给一句简短的中文描述（方便后续工具直接复用，无需再调模型）。

输出严格 JSON，字段如下：

1. `input_box_id`: 主功能的输入框编号（如 "I1"），找不到给 null。
2. `submit_chain_ids`: 主功能"提交按钮链"编号数组（1~3 个），按点击顺序。
   - 一步式 (直接点击触发生成) → 1 个；两段式 (先 ↑ 再"开始生成") → 2 个；以此类推。
   - 如果页面是登录页/支付页/纯展示页，返回 []，并在 reason 里说明。
3. `key_elements`: 一个对象，key = 元素角色，value = 按钮编号数组（每个角色 0~2 个）。
   **支持的角色（任意子集，找不到就省略 key，不要返回空数组或 null）**：
{ROLES}
4. `descriptions`: 一个对象，key = **你在上面 input_box_id / submit_chain_ids /
   key_elements 中提到过的所有编号**（按钮用整数 key，输入框用 "I1" 这种字符串 key），
   value = 一句话简短中文描述（10~30 字），形如："右下角发送按钮，点后开始生成游戏"。
   **不要给你没提到的编号生成描述**——只描述你识别出来的有角色的元素。
5. `reason`: 1~3 句中文说明你**整体**为什么这么挑（特别是 submit_chain 的理由）。

强约束：
- **submit_chain 不能选"购买/充值/支付/订阅/开通会员"按钮**——那是付费按钮不是试用按钮。
  pricing 角色可以选**通往**定价/积分页的"链接"（如 footer 的 'About credits'、header 的 'Pricing'），但**不要选**"立即购买" / "Pay Now" 这类直接付款按钮。
- 不能确定的角色直接省略，宁可少选不要乱选。
- 如果一个角色在页面上有多个候选，只挑你认为最显眼/最权威的 1~2 个。

示例输出：
{
  "input_box_id": "I1",
  "submit_chain_ids": [12],
  "key_elements": {
    "login": [8],
    "pricing": [22],
    "faq": [24],
    "home": [1],
    "profile": [9]
  },
  "descriptions": {
    "I1": "主功能输入框，让用户描述要生成的游戏内容",
    "12": "右下角的箭头按钮，提交描述并触发游戏生成流程",
    "8": "右上角 Sign in 按钮，未登录用户的登录入口",
    "22": "footer 的 About credits 链接，通往积分计费说明页",
    "24": "footer 的 FAQ 链接，跳到常见问题页",
    "1": "左上角站点 Logo，点击返回首页",
    "9": "头像菜单，已登录用户访问个人设置"
  },
  "reason": "I1 是主输入框；12 号是右下角发送箭头（提交按钮）；8 号是右上角 Sign in；22 号是 footer 的 About credits 链接；24 号是 footer 的 FAQ；1 号是左上角 Logo（首页）；9 号是头像菜单。"
}
""".replace("{ROLES}", _format_roles_for_prompt())


def _build_vision_user_payload(
    buttons: list[dict],
    inputs: list[dict],
    demo_text: str,
    url: str,
) -> list[dict]:
    """构造 messages[1].content 的 multimodal payload（含图）。"""

    listing = {
        "page_url": url,
        "demo_text": demo_text[:80],
        "buttons": [
            {
                "id": b.get("id"),
                "tag": b.get("tag"),
                "text": (b.get("text") or "")[:30],
                "aria": (b.get("aria") or "")[:60],
                "cls": (b.get("cls") or "")[:80],
            }
            for b in buttons
        ],
        "inputs": [
            {
                "id": i.get("id"),
                "kind": i.get("kind"),
                "placeholder": (i.get("placeholder") or "")[:60],
            }
            for i in inputs
        ],
    }
    text_part = (
        "下面 JSON 列出了截图里所有被标注的元素，请结合截图找出主功能的输入框和提交按钮链。\n"
        + json.dumps(listing, ensure_ascii=False)
    )
    # image 用 data URI 占位，调用方会塞进来
    return [{"type": "text", "text": text_part}]


async def call_vision_api(
    base_url: str,
    api_key: str,
    model: str,
    image_bytes: bytes,
    buttons: list[dict],
    inputs: list[dict],
    demo_text: str,
    url: str,
    timeout: float = 90.0,
    mode: str = "minimal",
) -> Optional[dict]:
    """调 OpenAI 兼容 multimodal API，返回 JSON 结果。失败返回 None。

    ``mode``:
    - ``"minimal"``（默认）：仅识别 submit_chain + input_box，token 消耗少，
      用于日常爬取流程。
    - ``"full"``：额外识别一组**关键元素**（登录 / 定价 / FAQ / 个人中心 ...），
      token 消耗略增，仅用于"高精度训练"。
    """

    if not (base_url and api_key and model):
        log.info("[vision] 配置不完整（base_url/api_key/model 至少一项为空），跳过视觉分析")
        return None
    if not buttons:
        log.info("[vision] 当前页面没有任何候选按钮，跳过视觉分析")
        return None

    b64 = base64.b64encode(image_bytes).decode("ascii")
    data_uri = f"data:image/png;base64,{b64}"

    user_content = _build_vision_user_payload(buttons, inputs, demo_text, url)
    user_content.append({"type": "image_url", "image_url": {"url": data_uri}})

    system_prompt = _VISION_SYSTEM_PROMPT_TRAIN if mode == "full" else _VISION_SYSTEM_PROMPT

    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.0,
    }
    body["response_format"] = {"type": "json_object"}

    api_url = base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    log.info(
        "[vision] 调用视觉模型: %s @ %s（mode=%s 候选按钮 %d 个、输入框 %d 个，图片 ~%.0fKB）",
        model, base_url, mode, len(buttons), len(inputs), len(image_bytes) / 1024,
    )

    # 关掉系统代理，避免 Windows 上 WPAD/PAC 拦截 https 请求
    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        try:
            resp = await client.post(api_url, headers=headers, json=body)
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (400, 422):
                log.info("[vision] response_format 不被支持，移除后重试")
                body.pop("response_format", None)
                try:
                    resp = await client.post(api_url, headers=headers, json=body)
                    resp.raise_for_status()
                except Exception:
                    log.exception("[vision] 视觉模型调用失败（重试也失败）")
                    return None
            else:
                log.exception("[vision] 视觉模型调用失败")
                return None
        except Exception:
            log.exception("[vision] 视觉模型调用失败")
            return None

    try:
        data = resp.json()
        content: str = data["choices"][0]["message"]["content"]
    except Exception:
        log.exception("[vision] 视觉模型响应解析失败")
        return None

    raw = content.strip()
    if "{" in raw and "}" in raw:
        raw = raw[raw.index("{") : raw.rindex("}") + 1]
    try:
        parsed = json.loads(raw)
    except Exception:
        log.exception("[vision] 视觉模型返回不是合法 JSON: %s", content[:300])
        return None
    return parsed


# ---- ID → 指纹 / 计划 --------------------------------------------------

def _make_button_fingerprint(
    b: dict,
    note: str = "",
    *,
    description: str = "",
    semantic_role: str = "",
) -> ButtonFingerprint:
    """从 buttons_meta 单条元素信息构造完整的 ButtonFingerprint。

    - 参与匹配的字段（tag/text_eq/text_contains/cls_contains/aria_contains/dom_idx）
      按既定规则提取，行为跟旧版完全一致
    - 不参与匹配的"调研字段"全部从 b 复制过来，照单全收
    - description / semantic_role 由调用方传入（视觉模型给的角色 + 描述）
    """

    text = (b.get("text") or "").strip()
    cls = (b.get("cls") or "").strip()
    aria = (b.get("aria") or "").strip()
    fp = ButtonFingerprint(
        tag=(b.get("tag") or ""),
        # 总是把 vision 标注时的 dom_idx 记下来，作为"无语义线索"时的兜底
        dom_idx=int(b.get("dom_idx", -1)) if isinstance(b.get("dom_idx"), int) else -1,
        note=note,
        # ---- 调研字段：照单全收 ----
        elem_id=str(b.get("elem_id") or ""),
        name=str(b.get("name") or ""),
        role=str(b.get("role") or ""),
        href=str(b.get("href") or ""),
        type=str(b.get("type") or ""),
        value=str(b.get("value") or ""),
        placeholder=str(b.get("placeholder") or ""),
        data_attrs=dict(b.get("data_attrs") or {}),
        cls_full=str(b.get("cls_full") or ""),
        text_full=str(b.get("text_full") or ""),
        aria_full=str(b.get("aria_full") or ""),
        title_full=str(b.get("title_full") or ""),
        bbox=dict(b.get("bbox") or {}),
        css_selector=str(b.get("css_selector") or ""),
        outer_html_excerpt=str(b.get("outer_html_excerpt") or ""),
        description=str(description or ""),
        semantic_role=str(semantic_role or ""),
    )
    # 文本短（图标/箭头）用完全等于，文本长用 contains
    if text:
        if len(text) <= 4:
            fp.text_eq = text
        else:
            fp.text_contains = text[:24]
    # class 取一个有意义的 token（带 -btn / -button / send / submit / primary 的）
    if cls:
        cls_tokens = [t for t in re.split(r"\s+", cls) if t]
        meaningful = None
        for t in cls_tokens:
            if re.search(r"(btn|button|send|submit|generate|primary|action)", t, re.IGNORECASE):
                meaningful = t
                break
        if meaningful:
            fp.cls_contains = meaningful
    if aria:
        fp.aria_contains = aria[:24]
    return fp


def _make_input_fingerprint(ib: dict, description: str = "") -> InputFingerprint:
    """从 inputs_meta 单条元素信息构造完整的 InputFingerprint。"""

    placeholder = (ib.get("placeholder") or "")
    return InputFingerprint(
        kind=str(ib.get("kind") or ""),
        placeholder_contains=placeholder[:20] if placeholder else "",
        elem_id=str(ib.get("elem_id") or ""),
        name=str(ib.get("name") or ""),
        role=str(ib.get("role") or ""),
        type=str(ib.get("type") or ""),
        placeholder_full=str(ib.get("placeholder") or "")[:200],
        data_attrs=dict(ib.get("data_attrs") or {}),
        cls_full=str(ib.get("cls_full") or ""),
        bbox=dict(ib.get("bbox") or {}),
        css_selector=str(ib.get("css_selector") or ""),
        outer_html_excerpt=str(ib.get("outer_html_excerpt") or ""),
        description=str(description or ""),
    )


def _button_id_to_fp(
    cid_int: int,
    button_by_id: dict,
    note: str,
    *,
    allow_pay: bool = False,
    role: str = "submit",
    description: str = "",
) -> Optional[ButtonFingerprint]:
    """单个按钮 ID → ButtonFingerprint，附带付费按钮安全检查。

    submit 角色严格拒绝付费按钮；其它角色（如 pricing）允许出现"定价"字样链接。
    `description` 是视觉模型给"这个按钮"的一句话描述（来自 prompt 里的 descriptions 字段）。
    """

    b = button_by_id.get(cid_int)
    if not b:
        return None
    if not allow_pay:
        for s in (b.get("text"), b.get("aria"), b.get("title"), b.get("cls")):
            if s and _PAY_PATTERN.search(s):
                log.warning(
                    "[vision] 角色=%s 模型把疑似付费按钮 (id=%s text=%r) 当成了目标元素，跳过",
                    role, cid_int, b.get("text"),
                )
                return None
    fp_note = f"{role}: {note}" if note else role
    return _make_button_fingerprint(
        b,
        note=fp_note[:200],
        description=description,
        semantic_role=role,
    )


def _normalize_descriptions(raw: object) -> dict[str, str]:
    """把模型返回的 ``descriptions`` 字段归一成 ``{"<id>": "<text>", ...}``。

    模型给的 key 可能是 ``12``（int）、``"12"``、``"I1"`` 这几种形态，
    这里全部转成 str 方便 lookup。
    """

    out: dict[str, str] = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        if v is None:
            continue
        key = str(k).strip()
        if not key:
            continue
        out[key] = str(v)[:200]
    return out


def _all_elements_inventory(
    buttons: list[dict],
    inputs: list[dict],
    descriptions: dict[str, str],
    role_by_id: dict[int, str],
) -> dict:
    """把本次视觉分析标注的"全部按钮 + 输入框"打包成可序列化的"页面元素地图"。

    每条目都尽量带上 HTML id / name / data-* / href / type / bbox / css_selector /
    outerHTML 摘要、视觉编号 / dom_idx、模型给的描述 / 角色（如有）。
    这份数据**不参与** matches/点击决策，只是个"以后其它爬虫工具直接读"的索引。
    """

    inv_buttons: list[dict] = []
    for b in buttons:
        vid = b.get("id")
        try:
            vid_int = int(vid)
            desc_key = str(vid_int)
        except (TypeError, ValueError):
            vid_int = -1
            desc_key = str(vid)
        entry = {
            "vision_id": vid,
            "dom_idx": b.get("dom_idx"),
            "tag": b.get("tag"),
            "text": b.get("text"),
            "aria": b.get("aria"),
            "title": b.get("title"),
            "cls": b.get("cls"),
            # 完整调研字段（来自 _ANNOTATE_JS 的 richElementInfo）
            "elem_id": b.get("elem_id"),
            "name": b.get("name"),
            "role": b.get("role"),
            "href": b.get("href"),
            "type": b.get("type"),
            "value": b.get("value"),
            "placeholder": b.get("placeholder"),
            "data_attrs": b.get("data_attrs") or {},
            "cls_full": b.get("cls_full"),
            "text_full": b.get("text_full"),
            "aria_full": b.get("aria_full"),
            "title_full": b.get("title_full"),
            "bbox": b.get("bbox") or {},
            "css_selector": b.get("css_selector"),
            "outer_html_excerpt": b.get("outer_html_excerpt"),
            # 视觉模型给的语义（仅当被识别到角色时才有）
            "description": descriptions.get(desc_key, ""),
            "semantic_role": role_by_id.get(vid_int, ""),
        }
        inv_buttons.append(entry)

    inv_inputs: list[dict] = []
    for ib in inputs:
        vid = ib.get("id")
        entry = {
            "vision_id": vid,
            "dom_idx": ib.get("dom_idx"),
            "kind": ib.get("kind"),
            "placeholder": ib.get("placeholder"),
            "elem_id": ib.get("elem_id"),
            "name": ib.get("name"),
            "role": ib.get("role"),
            "type": ib.get("type"),
            "data_attrs": ib.get("data_attrs") or {},
            "cls_full": ib.get("cls_full"),
            "bbox": ib.get("bbox") or {},
            "css_selector": ib.get("css_selector"),
            "outer_html_excerpt": ib.get("outer_html_excerpt"),
            "description": descriptions.get(str(vid), ""),
        }
        inv_inputs.append(entry)

    return {"buttons": inv_buttons, "inputs": inv_inputs}


def build_plan_from_vision_result(
    result: dict,
    buttons: list[dict],
    inputs: list[dict],
    vision_model: str,
) -> Optional[VisionPlan]:
    """把视觉模型返回的 JSON 转成持久化用的 VisionPlan。

    submit_chain 是核心字段（必填，付费安全检查严格）；
    input_box 可选；
    key_elements 也可选——存在则一并转成指纹存进 plan。
    任一 submit_chain 步骤命中付费按钮 → 整个计划被拒绝（避免误扣费）。
    key_elements 里某个角色失败 → 仅丢弃这个角色，不影响整体。

    **副产物**：
    - 把模型给的 ``descriptions`` 字段填到对应指纹的 ``description`` 上
    - 用 ``buttons / inputs`` 构造**整页元素地图** ``all_elements``（全部按钮 + 输入框的完整指纹）
    - 把 ``result`` 整体（裁切后）存进 ``vision_raw_result``，便于后续诊断
    """

    if not isinstance(result, dict):
        return None
    chain_ids = result.get("submit_chain_ids") or []
    if not isinstance(chain_ids, list) or not chain_ids:
        log.info("[vision] 模型未给出提交按钮链，无法生成计划: %s", result.get("reason"))
        return None

    button_by_id = {b["id"]: b for b in buttons if "id" in b}
    reason = result.get("reason", "")
    descriptions = _normalize_descriptions(result.get("descriptions"))
    role_by_id: dict[int, str] = {}  # 收集 "vid -> 'submit'/'login'/'pricing'/..." 映射

    chain_fps: list[ButtonFingerprint] = []
    for cid in chain_ids:
        try:
            cid_int = int(cid)
        except (TypeError, ValueError):
            log.info("[vision] 链中包含非整数 ID: %r，丢弃整个计划", cid)
            return None
        fp = _button_id_to_fp(
            cid_int, button_by_id, reason,
            allow_pay=False, role="submit",
            description=descriptions.get(str(cid_int), ""),
        )
        if fp is None:
            log.info(
                "[vision] 提交链中 ID=%s 无效或命中付费 pattern，丢弃整个计划",
                cid_int,
            )
            return None
        chain_fps.append(fp)
        role_by_id[cid_int] = "submit"

    input_id = result.get("input_box_id")
    input_fp: Optional[InputFingerprint] = None
    if input_id:
        input_by_id = {i["id"]: i for i in inputs if "id" in i}
        ib = input_by_id.get(str(input_id))
        if ib:
            input_fp = _make_input_fingerprint(
                ib,
                description=descriptions.get(str(input_id), ""),
            )

    # 解析 key_elements：每个角色独立处理，单个角色失败不影响其它。
    # pricing 角色允许包含"定价"字样链接（不视作付费按钮），其它角色严格过滤付费按钮。
    key_elements: dict[str, list[ButtonFingerprint]] = {}
    raw_keys = result.get("key_elements") or {}
    if isinstance(raw_keys, dict):
        valid_roles = {role for role, _ in KEY_ELEMENT_ROLES}
        for role, ids in raw_keys.items():
            if role not in valid_roles or not isinstance(ids, list) or not ids:
                continue
            allow_pay = role == "pricing"  # 定价页入口可以含"定价/Pricing"字样
            fps: list[ButtonFingerprint] = []
            for cid in ids[:2]:  # 每个角色最多保留 2 个
                try:
                    cid_int = int(cid)
                except (TypeError, ValueError):
                    continue
                fp = _button_id_to_fp(
                    cid_int, button_by_id, reason,
                    allow_pay=allow_pay, role=role,
                    description=descriptions.get(str(cid_int), ""),
                )
                if fp is not None:
                    fps.append(fp)
                    # 同一个按钮可能同时担任 submit + 别的角色（罕见），
                    # 只在还没记过角色时才记，避免覆盖 submit
                    role_by_id.setdefault(cid_int, role)
            if fps:
                key_elements[role] = fps

    # 整页元素地图：所有按钮 + 输入框的完整指纹（含 description / semantic_role）
    all_elements = _all_elements_inventory(
        buttons=buttons,
        inputs=inputs,
        descriptions=descriptions,
        role_by_id=role_by_id,
    )

    # 模型原始返回（裁掉过大的字段）作为诊断信息一并存盘
    raw_safe = {
        "input_box_id": result.get("input_box_id"),
        "submit_chain_ids": result.get("submit_chain_ids"),
        "key_elements": result.get("key_elements"),
        "descriptions": descriptions,
        "reason": (result.get("reason") or "")[:500],
    }

    plan = VisionPlan(
        submit_chain=chain_fps,
        input_box=input_fp,
        vision_model=vision_model,
        key_elements=key_elements,
        all_elements=all_elements,
        vision_raw_result=raw_safe,
    )
    return plan


# ---- 在当前 DOM 里按指纹查找 -------------------------------------------

async def find_buttons_by_fingerprints(
    list_buttons_fn,
    fingerprints: list[ButtonFingerprint],
) -> Optional[list[tuple[int, str]]]:
    """逐个指纹在当前 DOM 中找匹配按钮，返回 [(idx, label), ...]；
    任何一个找不到返回 None（让上层回退）。

    ``list_buttons_fn`` 是一个 ``async () -> list[dict]``，复用 explorer
    里的 ``_list_buttons`` 实现即可（在那里通过同样的 selector + 计数得到 idx）。
    """

    buttons = await list_buttons_fn()
    if not buttons:
        log.info("[vision] 当前页 _list_buttons 返回空，无法匹配指纹")
        return None
    out: list[tuple[int, str]] = []
    used_idx: set[int] = set()
    for fp in fingerprints:
        chosen: Optional[dict] = None
        for b in buttons:
            if b.get("idx") in used_idx:
                continue
            if fp.matches(b):
                chosen = b
                break
        if not chosen:
            # 给一份诊断信息便于排查："为什么这条指纹没找到对应按钮"
            same_idx = next((b for b in buttons if b.get("idx") == fp.dom_idx), None)
            log.info(
                "[vision] 指纹未命中：tag=%s text_eq=%r cls_contains=%r aria_contains=%r dom_idx=%d"
                "  当前 DOM 同 idx 按钮: %s",
                fp.tag, fp.text_eq, fp.cls_contains, fp.aria_contains, fp.dom_idx,
                (
                    "idx=%d tag=%s text=%r aria=%r"
                    % (same_idx["idx"], same_idx.get("tag"), (same_idx.get("text") or "")[:20], (same_idx.get("aria") or "")[:20])
                    if same_idx else "（无）"
                ),
            )
            return None
        used_idx.add(chosen["idx"])
        label = (chosen.get("text") or chosen.get("aria") or chosen.get("title") or chosen.get("cls") or "")[:40]
        out.append((chosen["idx"], label))
    return out


async def find_input_by_fingerprint(
    list_inputs_fn,
    fp: Optional[InputFingerprint],
) -> Optional[dict]:
    """在当前 DOM 中按 InputFingerprint 找输入框，返回 ``{kind, idx, ...}``。"""

    if fp is None:
        return None
    inputs = await list_inputs_fn()
    for cand in inputs or []:
        if fp.matches(cand):
            return cand
    return None


# ---- 高精度训练：多次采样 + 投票 ---------------------------------------

# 训练时 page 的滚动模式（用来在不同视口下重复让模型识别同一组按钮）。
# 顺序与下标一一对应，索引超出列表长度会循环回 "top"，所以 samples 可以是任意正整数。
_TRAIN_SCROLL_MODES = ("top", "middle", "bottom")


async def _scroll_to(page, mode: str) -> None:
    """按 mode 滚动到指定区域：top / middle / bottom。失败不抛。"""

    try:
        if mode == "top":
            await page.evaluate("window.scrollTo(0, 0)")
        elif mode == "middle":
            await page.evaluate(
                "window.scrollTo(0, Math.max(0, (document.body.scrollHeight || 0) / 2))"
            )
        elif mode == "bottom":
            await page.evaluate(
                "window.scrollTo(0, document.body.scrollHeight || 0)"
            )
    except Exception:
        log.exception("[train] 滚动 page 失败 (mode=%s)", mode)


async def train_vision_plan(
    page,
    *,
    base_url: str,
    api_key: str,
    model: str,
    demo_text: str = "Hello, please introduce yourself in one sentence.",
    samples: int = 3,
    emit: EventCallback = _noop_emit,
) -> tuple[Optional[VisionPlan], dict]:
    """**高精度训练**：在当前页面对视觉模型采样 ``samples`` 次（默认 3 次：
    分别滚动到 top/middle/bottom 后各采一次截图），每次问模型"该点哪些按钮"，
    最后对按钮链做**多数投票**，把赢家保存到本地 cache。

    适用场景：用户在 GUI 上明确点了"训练视觉指纹（高精度）"按钮，准确率优先、
    可以接受更多的 LLM token 消耗（因为只跑一次）。

    返回 ``(plan, stats)``：
    - plan: 训练好的 VisionPlan（已写入 cache，trained=True）；失败时为 None
    - stats: 训练统计字典，包含每次采样的详细原始结果，便于在 GUI 上展示
    """

    samples = max(1, min(int(samples or 1), 6))
    scroll_modes = [_TRAIN_SCROLL_MODES[i % len(_TRAIN_SCROLL_MODES)] for i in range(samples)]

    page_url = page.url
    emit(
        "train_start",
        {"url": page_url, "samples": samples, "scroll_modes": scroll_modes, "model": model},
    )
    log.info(
        "[train] 开始训练视觉指纹: url=%s samples=%d model=%s",
        page_url, samples, model,
    )

    attempts: list[dict] = []

    for idx, scroll in enumerate(scroll_modes):
        emit(
            "train_sample_start",
            {"index": idx + 1, "total": samples, "scroll": scroll},
        )
        await _scroll_to(page, scroll)
        # 给前端一点时间响应滚动（lazy load、sticky header 等）
        await asyncio.sleep(1.0)

        buttons_meta, inputs_meta = await annotate_buttons(page)
        if not buttons_meta:
            log.info("[train] 第 %d 次采样无可标注按钮，跳过", idx + 1)
            await clear_annotations(page)
            attempts.append({
                "index": idx + 1,
                "scroll": scroll,
                "error": "no_visible_buttons",
            })
            emit(
                "train_sample_done",
                {"index": idx + 1, "scroll": scroll, "ok": False, "error": "no_visible_buttons"},
            )
            continue

        png = b""
        try:
            png = await page.screenshot(full_page=True, type="png")
        except Exception:
            log.exception("[train] 截图失败")
        await clear_annotations(page)

        if not png:
            attempts.append({
                "index": idx + 1,
                "scroll": scroll,
                "error": "screenshot_failed",
            })
            emit(
                "train_sample_done",
                {"index": idx + 1, "scroll": scroll, "ok": False, "error": "screenshot_failed"},
            )
            continue

        result = await call_vision_api(
            base_url=base_url,
            api_key=api_key,
            model=model,
            image_bytes=png,
            buttons=buttons_meta,
            inputs=inputs_meta,
            demo_text=demo_text,
            url=page_url,
            mode="full",  # 高精度训练用完整版 prompt，让模型一次性吐出 key_elements
        )
        if not result:
            attempts.append({
                "index": idx + 1,
                "scroll": scroll,
                "error": "vision_api_failed",
            })
            emit(
                "train_sample_done",
                {"index": idx + 1, "scroll": scroll, "ok": False, "error": "vision_api_failed"},
            )
            continue

        chain_ids = result.get("submit_chain_ids") or []
        input_id = result.get("input_box_id")
        reason = result.get("reason", "")

        # 把 vision id 映射成"物理位置 dom_idx"，用 dom_idx 序列作为投票 key
        button_by_id = {b["id"]: b for b in buttons_meta if "id" in b}

        def _ids_to_dom(ids: list) -> tuple[list[int], list[str]]:
            doms, labs = [], []
            for cid in ids or []:
                try:
                    cid_int = int(cid)
                except (TypeError, ValueError):
                    continue
                b = button_by_id.get(cid_int)
                if not b:
                    continue
                doms.append(int(b.get("dom_idx", -1)))
                labs.append(
                    (b.get("text") or b.get("aria") or b.get("title") or b.get("cls") or "")[:40]
                )
            return doms, labs

        chain_dom, chain_labels = _ids_to_dom(chain_ids)

        # key_elements 也转成"角色 -> [dom_idx]"，便于后面按角色独立投票
        raw_key_elements = result.get("key_elements") or {}
        if not isinstance(raw_key_elements, dict):
            raw_key_elements = {}
        valid_roles = {role for role, _ in KEY_ELEMENT_ROLES}
        key_elements_dom: dict[str, list[int]] = {}
        key_elements_labels: dict[str, list[str]] = {}
        for role, ids in raw_key_elements.items():
            if role not in valid_roles:
                continue
            doms, labs = _ids_to_dom(ids if isinstance(ids, list) else [])
            if doms:
                key_elements_dom[role] = doms[:2]
                key_elements_labels[role] = labs[:2]

        attempt: dict = {
            "index": idx + 1,
            "scroll": scroll,
            "submit_chain_ids": chain_ids,
            "submit_chain_dom_idx": chain_dom,
            "submit_chain_labels": chain_labels,
            "input_box_id": input_id,
            "key_elements_ids": {k: v for k, v in raw_key_elements.items() if k in valid_roles},
            "key_elements_dom_idx": key_elements_dom,
            "key_elements_labels": key_elements_labels,
            "reason": reason,
            # 内部字段（不会进 stats）：保留供 winner 构造 plan 用
            "_buttons_meta": buttons_meta,
            "_inputs_meta": inputs_meta,
            "_raw_result": result,
        }
        attempts.append(attempt)
        emit(
            "train_sample_done",
            {
                "index": idx + 1,
                "scroll": scroll,
                "ok": True,
                "chain_dom_idx": chain_dom,
                "chain_labels": chain_labels,
                "input_id": input_id,
                "key_elements": key_elements_labels,
                "reason": reason[:120],
            },
        )
        log.info(
            "[train] 第 %d/%d 次采样 (scroll=%s) → chain_dom=%s labels=%s key_elements=%s",
            idx + 1, samples, scroll, chain_dom, chain_labels, key_elements_labels,
        )

    # ---- 聚合 ----
    successful = [a for a in attempts if a.get("submit_chain_dom_idx")]
    stats: dict = {
        "url": page_url,
        "model": model,
        "samples_requested": samples,
        "samples_succeeded": len(successful),
        "attempts": [
            {k: v for k, v in a.items() if not k.startswith("_")} for a in attempts
        ],
    }

    if not successful:
        log.warning("[train] 所有采样都没拿到有效按钮链")
        emit(
            "train_failed",
            {"reason": "all_samples_failed", "samples_total": len(attempts)},
        )
        return None, stats

    # ---- submit_chain 投票（核心字段，必须有赢家） ----
    chain_votes = Counter(tuple(a["submit_chain_dom_idx"]) for a in successful)
    winner_key, winner_votes = chain_votes.most_common(1)[0]
    confidence = winner_votes / len(successful)

    stats["votes"] = {",".join(str(x) for x in k): v for k, v in chain_votes.items()}
    stats["winner_chain_dom_idx"] = list(winner_key)
    stats["winner_votes"] = winner_votes
    stats["confidence"] = round(confidence, 3)

    # 取**首次**出现 winner 链的采样作为 submit_chain 的 plan 基础
    winner_attempt = next(
        a for a in successful if tuple(a["submit_chain_dom_idx"]) == winner_key
    )
    plan = build_plan_from_vision_result(
        winner_attempt["_raw_result"],
        winner_attempt["_buttons_meta"],
        winner_attempt["_inputs_meta"],
        model,
    )
    if plan is None or not plan.submit_chain:
        log.warning("[train] 赢家方案被拒绝（可能命中付费按钮或为空）")
        emit("train_failed", {"reason": "winner_plan_rejected"})
        return None, stats

    # ---- key_elements 按角色独立投票 ----
    # 思路：把 submit_chain 用 winner 单一采样的结果是为了保证按钮链顺序一致；
    # key_elements 各角色彼此独立，赢家可以来自不同采样（"login 角色看采样 1 最准，
    # pricing 角色看采样 3 最准"）。每个角色单独投票后，从首次给出该赢家的采样
    # 反查 buttons_meta，重新生成指纹。
    all_roles = set()
    for a in successful:
        all_roles.update(a.get("key_elements_dom_idx", {}).keys())

    aggregated_key_elements: dict[str, list[ButtonFingerprint]] = {}
    key_elements_stats: dict[str, dict] = {}
    for role in all_roles:
        role_votes_counter = Counter(
            tuple(a.get("key_elements_dom_idx", {}).get(role, []))
            for a in successful
        )
        role_winner, role_votes = role_votes_counter.most_common(1)[0]
        # 如果赢家是空 tuple（多数采样都没识别到这个角色）→ 整体放弃这个角色
        if not role_winner:
            key_elements_stats[role] = {
                "winner_dom_idx": [],
                "votes": role_votes,
                "samples": len(successful),
                "decision": "dropped_majority_empty",
            }
            continue
        # 用首次给出 role_winner 的采样反查指纹
        winner_sample = next(
            a for a in successful
            if tuple(a.get("key_elements_dom_idx", {}).get(role, [])) == role_winner
        )
        winner_ids = winner_sample.get("key_elements_ids", {}).get(role) or []
        button_by_id = {b["id"]: b for b in winner_sample["_buttons_meta"] if "id" in b}
        allow_pay = role == "pricing"
        fps: list[ButtonFingerprint] = []
        for cid in winner_ids[:2]:
            try:
                cid_int = int(cid)
            except (TypeError, ValueError):
                continue
            fp = _button_id_to_fp(
                cid_int, button_by_id,
                winner_sample.get("reason", ""),
                allow_pay=allow_pay, role=role,
            )
            if fp is not None:
                fps.append(fp)
        if fps:
            aggregated_key_elements[role] = fps
        key_elements_stats[role] = {
            "winner_dom_idx": list(role_winner),
            "winner_labels": winner_sample.get("key_elements_labels", {}).get(role, []),
            "votes": role_votes,
            "samples": len(successful),
            "confidence": round(role_votes / len(successful), 3),
            "from_sample_index": winner_sample["index"],
            "decision": "accepted" if fps else "rejected_after_fp_check",
        }

    plan.key_elements = aggregated_key_elements
    plan.trained = True
    plan.samples = len(successful)
    plan.confidence = round(confidence, 3)

    stats["key_elements"] = key_elements_stats
    stats["key_elements_summary"] = {
        role: [(fp.text_eq or fp.aria_contains or fp.cls_contains or f"dom_idx={fp.dom_idx}")
               for fp in fps]
        for role, fps in aggregated_key_elements.items()
    }

    save_plan(page_url, plan)
    emit(
        "train_done",
        {
            "url": page_url,
            "chain_size": len(plan.submit_chain),
            "samples": plan.samples,
            "confidence": plan.confidence,
            "winner_chain_dom_idx": list(winner_key),
            "labels": winner_attempt["submit_chain_labels"],
            "key_elements": stats["key_elements_summary"],
        },
    )
    log.info(
        "[train] ✓ 训练完成: chain_size=%d samples=%d confidence=%.2f labels=%s "
        "key_elements=%s",
        len(plan.submit_chain), plan.samples, plan.confidence,
        winner_attempt["submit_chain_labels"],
        stats["key_elements_summary"],
    )
    return plan, stats
