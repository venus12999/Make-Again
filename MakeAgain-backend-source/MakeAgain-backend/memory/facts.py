"""结构化事实(facts)的通用读写助手,供召回 / 上下文构建复用。

facts 是 extract.py 抽取的稳定事实列表,每条形如:
    {"kind": "user|object|memory|emotion_trigger|goal|time", "fact": "...", "confidence": 0.8}

这里只提供零依赖的拼接与过滤,避免把 LLM / 情绪依赖带进 recall 这类纯本地模块。
"""
from __future__ import annotations

import os

# 与 extract.py / interview.py 的 facts kind 口径保持一致
FACT_KINDS = ("user", "object", "memory", "emotion_trigger", "goal", "time")

# ---- 事实即时固化快速通道（D-089 改动1，默认生效）----
# 只做纯函数过滤 + env 读取，零 LLM / 零 IO / 零依赖，供落库端与注入端共用同一开关口径。
FASTPATH_ENV = "USE_FACT_FASTPATH"
_FASTPATH_ENABLED_VALUES = frozenset(("1", "true", "yes", "on"))
FASTPATH_MIN_CONF = 0.8   # 快速通道只收显式高置信 fact
FASTPATH_MAX_N = 12       # 快速事实条数上限，防止无限膨胀
FASTPATH_KINDS = ("user", "object")


def _fact_str(f) -> str:
    if not isinstance(f, dict):
        return ""
    return str(f.get("fact") or "").strip()


def facts_text(facts) -> str:
    """把所有 fact 文本拼成一段(供召回做关键词匹配)。"""
    return " ".join(_fact_str(f) for f in (facts or []) if _fact_str(f))


def facts_for_context(facts, min_conf: float = 0.6, kinds=None, max_n: int = 2,
                      airi_kinds=None) -> list[str]:
    """过滤出高置信、指定 kind 的 fact 文本(去重、保序、截断)。

    confidence 缺失时视为通过(不因字段缺失丢信息);`kinds` 为 None 时不过滤 kind。
    D-080：`airi_kinds` 可选——AIRI 8 类细分类过滤（如 relationship/experience），
    默认 None 不影响现有行为；事实无 airi_kind 字段时不因缺字段被过滤掉。
    """
    allowed = set(kinds) if kinds else None
    allowed_airi = set(airi_kinds) if airi_kinds else None
    out: list[str] = []
    seen: set[str] = set()
    for f in (facts or []):
        if not isinstance(f, dict):
            continue
        if allowed is not None and f.get("kind") not in allowed:
            continue
        if allowed_airi is not None and f.get("airi_kind") is not None and f.get("airi_kind") not in allowed_airi:
            continue  # 有细分类才过滤；老事实无此字段时照常纳入，不破坏存量
        conf = f.get("confidence")
        if conf is not None:
            try:
                if float(conf) < min_conf:
                    continue
            except (TypeError, ValueError):
                pass
        text = _fact_str(f)
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= max_n:
            break
    return out


def fastpath_enabled() -> bool:
    """事实即时固化：默认生效（D-090 用户定——产品不需要给用户/部署方留开关）。

    显式设 USE_FACT_FASTPATH=0/off/false 可关闭，仅用于故障隔离/对照实验；
    正常产品运行永远走开臂。默认值从关翻成开，用户无感。
    """
    return (os.getenv(FASTPATH_ENV, "1") or "").strip().lower() in _FASTPATH_ENABLED_VALUES


def select_fast_facts(facts, *, min_conf: float = FASTPATH_MIN_CONF,
                      max_n: int = FASTPATH_MAX_N) -> list[str]:
    """挑「高置信 user/object」事实文本，供快速事实通道同步固化。

    与 facts_for_context 的差别：这里要求 confidence 字段**显式存在且 >= min_conf**
    （快速通道宁缺勿滥，低置信/缺字段不固化）；去重、保序、截断，零 LLM/零 IO。
    开关不在此函数内判断——落库端与注入端各自 gate，保证关闭时全链路零调用。
    """
    out: list[str] = []
    seen: set[str] = set()
    for f in (facts or []):
        if not isinstance(f, dict):
            continue
        if f.get("kind") not in FASTPATH_KINDS:
            continue
        conf = f.get("confidence")
        if conf is None:
            continue
        try:
            if float(conf) < min_conf:
                continue
        except (TypeError, ValueError):
            continue
        text = _fact_str(f)
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= max_n:
            break
    return out
