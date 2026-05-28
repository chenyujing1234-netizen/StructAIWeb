"""GUI 用户设置的本地持久化。

把上次窗口里填的 URL / CDP / Provider / API Key 等保存到用户主目录下的
``~/.structaiweb/settings.json``，下次启动 GUI 时自动回填。

设计要点：
- **不放在项目目录**：项目目录可能会被 git 仓库追踪，避免 API Key 误提交。
- **按 provider 分桶保存 API Key**：``llm_api_keys`` 是 ``{provider: key}`` 字典，
  这样切换 Provider 时不会把旧 Key 覆盖掉，回到旧 Provider 立刻能用。
- **文件权限收紧**：保存后尝试 ``chmod 0o600``（Windows 上 chmod 行为有限，
  但聊胜于无）。
- **解析失败兜底**：JSON 损坏时直接返回默认设置，不抛异常。
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict


log = logging.getLogger("scraper.settings")


@dataclass
class GuiSettings:
    """GUI 表单里所有"上次填了什么"应该被记住的字段。"""

    url: str = "https://laughchat.cn/home"
    cdp_endpoint: str = "http://127.0.0.1:9222"
    max_pages: int = 8
    llm_provider: str = "none"
    # provider -> api_key（dashscope / openai / deepseek / custom 等各自独立）
    llm_api_keys: Dict[str, str] = field(default_factory=dict)
    llm_base_url: str = ""
    llm_model: str = ""
    try_demo: bool = True
    demo_text: str = "你好，请用一句话介绍你自己。"
    # 视觉模型识别"该点哪个按钮"：默认关闭，开启需要 LLM 配置可用（默认复用 llm_*）。
    # 默认模型走阿里百炼（DashScope OpenAI 兼容模式），无需自备 OpenAI 账号。
    use_vision_locator: bool = False
    vision_model: str = "qwen-vl-max-latest"

    def get_api_key(self, provider: str) -> str:
        if not provider:
            return ""
        return self.llm_api_keys.get(provider, "") or ""

    def set_api_key(self, provider: str, key: str) -> None:
        if not provider:
            return
        key = (key or "").strip()
        if key:
            self.llm_api_keys[provider] = key
        else:
            # 用户清空了输入框，把这条记录也删掉
            self.llm_api_keys.pop(provider, None)


def settings_dir() -> Path:
    """``~/.structaiweb/`` —— 跨平台用户配置目录。"""

    base = Path(os.path.expanduser("~")) / ".structaiweb"
    base.mkdir(parents=True, exist_ok=True)
    return base


def settings_path() -> Path:
    return settings_dir() / "settings.json"


def load_settings() -> GuiSettings:
    """从 settings.json 读取，文件不存在/格式损坏均返回默认值。"""

    path = settings_path()
    if not path.exists():
        log.info("settings.json 不存在，使用默认设置: %s", path)
        return GuiSettings()
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        log.exception("settings.json 解析失败，使用默认设置: %s", path)
        return GuiSettings()
    if not isinstance(data, dict):
        log.warning("settings.json 顶层不是 dict，使用默认设置: %s", path)
        return GuiSettings()

    s = GuiSettings()
    # 用字段名严格白名单赋值，避免被注入未知字段
    for key in s.__dataclass_fields__:
        if key in data:
            value = data[key]
            try:
                # 类型校正
                if key == "max_pages":
                    value = int(value)
                elif key in ("try_demo", "use_vision_locator"):
                    value = bool(value)
                elif key == "llm_api_keys":
                    if not isinstance(value, dict):
                        continue
                    value = {str(k): str(v) for k, v in value.items() if v}
                else:
                    if value is None:
                        value = ""
                    value = str(value)
                setattr(s, key, value)
            except Exception:
                log.exception("settings 字段 %s 类型转换失败，跳过", key)

    # 旧版本兼容：曾经只有 llm_api_key 单字段，迁移到字典里
    legacy_key = data.get("llm_api_key")
    if legacy_key and s.llm_provider and not s.get_api_key(s.llm_provider):
        s.set_api_key(s.llm_provider, str(legacy_key))
        log.info("已把旧版本的单 llm_api_key 迁移到 llm_api_keys[%s]", s.llm_provider)

    log.info(
        "加载 settings: url=%s cdp=%s provider=%s keys_for=%s",
        s.url, s.cdp_endpoint, s.llm_provider, list(s.llm_api_keys.keys()),
    )
    return s


def save_settings(s: GuiSettings) -> None:
    """写到 settings.json，写失败不抛异常（只记日志）。"""

    path = settings_path()
    try:
        payload = asdict(s)
        # 写临时文件再 rename，避免半写文件污染
        tmp = path.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        tmp.replace(path)
        try:
            os.chmod(path, 0o600)
        except Exception:
            # Windows 上 chmod 限制较多，忽略
            pass
        log.info("已保存 settings: %s", path)
    except Exception:
        log.exception("保存 settings 失败: %s", path)
