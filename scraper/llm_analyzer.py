"""LLM 整合层：把爬取到的多页面快照交给大模型，输出结构化字段 + 评分。

兼容 OpenAI 协议的服务都可以接：
- OpenAI 官方
- 阿里通义千问 DashScope 兼容模式
- DeepSeek
- 任何自建的 OpenAI 兼容网关

如果 provider == "none" 或没配 api_key，则跳过 LLM，由主程序使用启发式兜底。
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from typing import Optional

import httpx

from .extractor import PageSnapshot


SYSTEM_PROMPT = """你是一个 AI SaaS 应用调研助手。你的任务是阅读用户提供的若干个网页快照（来自同一款 AI SaaS 工具的不同子页面），然后输出一份关于这款工具的结构化调研报告。

严格要求：
1. 只输出一个合法 JSON 对象，不要带 markdown 代码块包裹，不要带任何前后注释。
2. 字段必须完全包含下方列出的所有键，缺值时填 null（is_free 用 true/false/null，列表用 []，字符串用 ""）。
3. 不要凭空捏造。如果证据不足，宁可填 null / "" / [] 也不要编。
4. 评分必须是 1~10 的整数。给分时请同时在 *_describe 字段里给出有理有据的判断（中文，2~5 句话）。
5. 评分维度的含义：
   - usability_score：易用性（界面是否清晰、上手成本、文档是否完善）。
   - effect_score：生成效果 / 智能水平 / 准确度。如果用户消息里包含 "demo_run" 字段（实际试用了一次主功能），必须重点参考实际输出；
     否则基于产品描述、示例、用户案例推断。
   - price_score：性价比（结合 pricing_info 判断价格相对效果是否合理；免费可用得高分；贵且效果不显著得低分）。
6. sub_capbility_list 中每个元素是 {"capbility": str, "descript": str}；descript 是一句话说明。一般 3~8 个子能力。
7. logo_url 必须从给定候选 logo 列表里挑选最像主 logo 的那一个，不要自己改 URL。

关于 is_free 与 pricing_info 的判断（**非常重要**）：
- 如果工具采用 "积分制 / credits / 余额 / 钱包 / 充值" 机制，本质上是一种付费墙：
  * 注册时赠送少量免费积分、用完必须充值的 → is_free = false（**不是真的免费**），pricing_info 必须说清"积分制、初始赠送多少、用完需充值"。
  * 完全没有免费层，必须先付费才能用任何核心功能 → is_free = false。
  * 有真正的免费 tier（不消耗任何积分就能持续使用主功能）→ is_free = true，但 pricing_info 同样要写清付费档位与积分单价。
- "Free trial / 限时试用 / 首次免费" 不算 free → is_free = false。
- pricing_info 要尽量给出具体数字：积分单价、充值套餐金额、订阅档位金额、对应每月可用次数。
- 看到 visible_text 里出现 "剩余 N 积分"/"N credits remaining"/"充值"/"开通会员"/"购买积分" 等字样，几乎都属于上述积分制/付费墙范畴。

输出 JSON schema：
{
  "name": str,
  "logo_url": str,
  "tagline": str,
  "description": str,
  "developer": str,
  "is_free": bool | null,
  "pricing_info": str,
  "sub_capbility_list": [ {"capbility": str, "descript": str}, ... ],
  "usability_score": int | null,
  "usability_describe": str,
  "effect_score": int | null,
  "effect_describe": str,
  "price_score": int | null,
  "price_describe": str
}
"""


REQUIRED_KEYS = [
    "name",
    "logo_url",
    "tagline",
    "description",
    "developer",
    "is_free",
    "pricing_info",
    "sub_capbility_list",
    "usability_score",
    "usability_describe",
    "effect_score",
    "effect_describe",
    "price_score",
    "price_describe",
]


def _snapshot_to_brief(snap: PageSnapshot, max_text: int = 3500) -> dict:
    """把 PageSnapshot 压缩成喂给 LLM 的更轻量字段。"""

    return {
        "url": snap.url,
        "title": snap.title,
        "meta_description": snap.meta_description,
        "og": {
            "site_name": snap.og_site_name,
            "title": snap.og_title,
            "description": snap.og_description,
            "image": snap.og_image,
        },
        "h1": snap.h1,
        "headings": snap.headings[:20],
        "footer_text": snap.footer_text,
        "candidate_logos": snap.candidate_logos[:8],
        "visible_text": snap.visible_text[:max_text],
    }


def build_user_payload(
    snapshots: list[PageSnapshot],
    start_url: str,
    demo_runs: Optional[list[dict]] = None,
) -> str:
    """构造发给 LLM 的用户消息（纯字符串，里面嵌入 JSON）。

    ``demo_runs`` 是若干次"在主功能输入框中真实输入文本并触发提交"的结果，
    形如 ``[{"input": "...", "output": "...", "url": "...", "submit_button": "..."}]``。
    """

    briefs = [_snapshot_to_brief(s) for s in snapshots]
    payload = {
        "start_url": start_url,
        "pages_count": len(briefs),
        "pages": briefs,
    }
    if demo_runs:
        # 把过长的输出截短，避免吃掉太多 context
        trimmed = []
        for run in demo_runs:
            trimmed.append(
                {
                    "url": (run.get("url") or "")[:300],
                    "submit_button": (run.get("submit_button") or "")[:60],
                    "input": (run.get("input") or "")[:300],
                    "output": (run.get("output") or "")[:1500],
                }
            )
        payload["demo_run"] = trimmed
    # 限制总长度，避免超 context
    text = json.dumps(payload, ensure_ascii=False)
    if len(text) > 60000:
        text = text[:60000] + "\n...[已截断]"

    return (
        "下面是从同一款 AI SaaS 工具不同子页面抓取到的数据（JSON）。\n"
        "如果包含 demo_run，那是我们已经实际在该工具里跑过一次，"
        "你判断 effect_score 时务必重点参考真实输出。\n"
        "请按系统消息中规定的 JSON schema 输出调研报告。\n\n"
        f"```json\n{text}\n```"
    )


def _strip_json(text: str) -> str:
    """把 LLM 可能多嘴的 markdown 围栏和废话剥掉，只留 JSON 主体。"""

    text = text.strip()
    # ```json ... ``` 包裹
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if m:
        return m.group(1)
    # 没有围栏，找第一个 { 到最后一个 }
    if "{" in text and "}" in text:
        return text[text.index("{") : text.rindex("}") + 1]
    return text


def _coerce_result(data: dict) -> dict:
    """把字段类型规范化，补齐缺失的键。"""

    out: dict = {}
    for key in REQUIRED_KEYS:
        out[key] = data.get(key)

    if not isinstance(out["sub_capbility_list"], list):
        out["sub_capbility_list"] = []
    else:
        norm: list[dict] = []
        for item in out["sub_capbility_list"]:
            if isinstance(item, dict):
                cap = str(item.get("capbility") or item.get("capability") or "").strip()
                desc = str(item.get("descript") or item.get("description") or "").strip()
                if cap:
                    norm.append({"capbility": cap, "descript": desc})
        out["sub_capbility_list"] = norm

    for score_key in ("usability_score", "effect_score", "price_score"):
        v = out.get(score_key)
        if isinstance(v, str):
            v = v.strip()
            try:
                v = float(v)
            except (ValueError, TypeError):
                v = None
        if isinstance(v, (int, float)):
            v = max(1, min(10, int(round(float(v)))))
        else:
            v = None
        out[score_key] = v

    if isinstance(out["is_free"], str):
        low = out["is_free"].lower().strip()
        if low in ("true", "yes", "免费", "是"):
            out["is_free"] = True
        elif low in ("false", "no", "否", "付费"):
            out["is_free"] = False
        else:
            out["is_free"] = None

    for str_key in (
        "name",
        "logo_url",
        "tagline",
        "description",
        "developer",
        "pricing_info",
        "usability_describe",
        "effect_describe",
        "price_describe",
    ):
        if out[str_key] is None:
            out[str_key] = ""
        elif not isinstance(out[str_key], str):
            out[str_key] = str(out[str_key])

    return out


async def call_llm(
    snapshots: list[PageSnapshot],
    start_url: str,
    base_url: str,
    api_key: str,
    model: str,
    timeout: float = 120.0,
    demo_runs: Optional[list[dict]] = None,
) -> dict:
    """调用 OpenAI 兼容接口，拿到结构化 JSON。"""

    user_payload = build_user_payload(snapshots, start_url, demo_runs=demo_runs)

    url = base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    body: dict = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_payload},
        ],
        "temperature": 0.2,
    }
    # 尽量逼模型输出 JSON
    body["response_format"] = {"type": "json_object"}

    print(f"[*] 调用 LLM: {model} @ {base_url}")
    async with httpx.AsyncClient(timeout=timeout) as client:
        try:
            resp = await client.post(url, headers=headers, json=body)
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # 某些接口不支持 response_format，去掉再试一次
            if exc.response.status_code in (400, 422):
                print("    [warn] response_format 不被支持，去掉后重试一次")
                body.pop("response_format", None)
                resp = await client.post(url, headers=headers, json=body)
                resp.raise_for_status()
            else:
                raise

    data = resp.json()
    try:
        content: str = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError) as exc:
        raise RuntimeError(f"LLM 返回格式异常: {data}") from exc

    raw_json = _strip_json(content)
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"LLM 输出无法解析为 JSON: {exc}\n原文片段:\n{raw_json[:500]}"
        ) from exc

    return _coerce_result(parsed)


def resolve_llm_settings(cfg: dict) -> Optional[tuple[str, str, str]]:
    """根据 provider 字段决定使用的 base_url / model / api_key。

    返回 None 表示禁用 LLM。
    """

    if not cfg:
        return None
    provider = (cfg.get("provider") or "none").lower().strip()
    if provider == "none":
        return None

    presets: dict = cfg.get("presets") or {}
    if provider == "custom":
        base_url = cfg.get("base_url") or ""
        model = cfg.get("model") or ""
    else:
        preset = presets.get(provider) or {}
        base_url = preset.get("base_url") or cfg.get("base_url") or ""
        model = cfg.get("model") or preset.get("model") or ""

    api_key = cfg.get("api_key") or ""
    if not (base_url and model and api_key):
        print(f"[!] LLM 配置不完整 (provider={provider})，跳过 LLM 整合。")
        return None
    return base_url, model, api_key
