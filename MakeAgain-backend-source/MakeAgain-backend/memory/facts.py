"""结构化事实(facts)的通用读写助手,供召回 / 上下文构建复用。

facts 是 extract.py 抽取的稳定事实列表,每条形如:
    {"kind": "user|object|memory|emotion_trigger|goal|time", "fact": "...", "confidence": 0.8}

这里只提供零依赖的拼接与过滤,避免把 LLM / 情绪依赖带进 recall 这类纯本地模块。
"""
from __future__ import annotations

import math
import os
import re
import zlib

# 与 extract.py / interview.py 的 facts kind 口径保持一致
FACT_KINDS = ("user", "object", "memory", "emotion_trigger", "goal", "time")

# ---- OpenClaw 零 LLM trigger/importance 注入通道 + provenance 四分类（本轮 A）----
# 一手证据：docs/PERSONAL_ASSISTANT_MEMORY_SURVEY2.md §4.1 / §5.1-A,B
#   memory-architecture.md（页面无日期，仓库最新 push 2026-11-29 → 现役代理 1.0）：
#   写时在记忆行尾打 `<!-- trigger: ... -->` + `<!-- importance: 1..10 -->`；
#   查询时词法 + 向量预过滤，>=0.65 才注入为隐藏块，每轮 <=3 条，**零 LLM**；
#   provenance 闭集 owner/agent/untrusted/system 存结构化字段，模型无法通过正文伪造；
#   被注入过的内容结构性标记，永不作为新记忆再抽取（recall-loop prevention）。
# 默认开（D-091 用户裁定"工程核心不该有开关"）：无标注存量 fact 天然不进通道 → 零行为变化；
# 显式 USE_TRIGGER_INJECTION=0 仅用于故障隔离/逐字节对照。
TRIGGER_ENV = "USE_TRIGGER_INJECTION"
TRIGGER_MIN_RELEVANCE = 0.65   # OpenClaw 注入阈值（来源自述参数，不作我们的 KPI）
TRIGGER_MAX_PER_TURN = 3       # 每轮最多注入条数
TRIGGER_MIN_IMPORTANCE = 6     # 自动注入的最低 importance（写时 1..10）
PROVENANCE_CLASSES = ("owner", "agent", "untrusted", "system")
AUTO_INJECT_ORIGINS = ("owner", "agent")            # untrusted / system 结构性 barred
NON_CANDIDATE_SESSION_KINDS = ("cron", "heartbeat", "sub_agent")  # 不成持久记忆候选
_SESSION_KINDS = ("interactive", "cron", "heartbeat", "sub_agent")

_TRIG_TOKEN_RE = re.compile(r"[一-鿿]|[a-zA-Z0-9]+")
_TRIGGER_COMMENT_RE = re.compile(r"<!--\s*trigger\s*:\s*([^>]*?)\s*-->", re.IGNORECASE)
_IMPORTANCE_COMMENT_RE = re.compile(r"<!--\s*importance\s*:\s*(\d{1,2})\s*-->", re.IGNORECASE)
_SPLIT_TRIGGER_RE = re.compile(r"[,，;；、\s]+")

# ---- 事实即时固化快速通道（D-089 改动1，默认生效）----
# 只做纯函数过滤 + env 读取，零 LLM / 零 IO / 零依赖，供落库端与注入端共用同一开关口径。
FASTPATH_ENV = "USE_FACT_FASTPATH"
_FASTPATH_ENABLED_VALUES = frozenset(("1", "true", "yes", "on"))
FASTPATH_MIN_CONF = 0.8   # 快速通道只收显式高置信 fact
FASTPATH_MAX_N = 12       # 快速事实条数上限，防止无限膨胀
FASTPATH_KINDS = ("user", "object")


def strip_trigger_comments(text) -> str:
    """剥掉行尾 trigger/importance 注释（OpenClaw 注入前会去掉这些注释）。

    只剥我们自己的两种注释，其它内容逐字节保留；无注释时原样返回（存量 fact 零变化）。
    """
    s = "" if text is None else str(text)
    if "<!--" not in s:
        return s.strip()
    s = _TRIGGER_COMMENT_RE.sub("", s)
    s = _IMPORTANCE_COMMENT_RE.sub("", s)
    return s.strip()


def _fact_str(f) -> str:
    if not isinstance(f, dict):
        return ""
    return strip_trigger_comments(f.get("fact"))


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


# ---------------------------------------------------------------------------
# OpenClaw 零 LLM 通道（纯函数，零 IO / 零 LLM / 零外部依赖）
# ---------------------------------------------------------------------------
def trigger_injection_enabled() -> bool:
    """trigger 注入通道默认生效；显式 0/off/false/no 仅用于故障隔离与逐字节对照。"""
    return (os.getenv(TRIGGER_ENV, "1") or "").strip().lower() not in {"0", "off", "false", "no"}


def normalize_origin_class(value) -> str:
    """provenance 闭集归一：未知/缺失一律 untrusted，**永不默认 owner**。

    关键安全性质：只读结构化字段，绝不扫描正文猜来源 —— 模型无法通过正文伪造 owner。
    """
    s = (str(value) if value is not None else "").strip().lower()
    return s if s in PROVENANCE_CLASSES else "untrusted"


def parse_triggers(value) -> list[str]:
    """触发词解析：字符串按逗号/中文逗号/分号/顿号/空白切分，去重保序，上限 12。"""
    parts = value if isinstance(value, (list, tuple, set)) else _SPLIT_TRIGGER_RE.split(str(value or ""))
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        t = str(p).strip()
        if not t or t in seen:
            continue
        seen.add(t)
        out.append(t)
        if len(out) >= 12:
            break
    return out


def annotate_fact(fact, *, triggers=(), importance=5, origin_class="untrusted",
                  source_session_kind="interactive", already_injected=False) -> dict:
    """写时打标：在 fact 行尾打 trigger/importance 注释，并写结构化 provenance 字段。

    - `fact` 文本末尾追加 `<!-- trigger: ... --> <!-- importance: N -->`（OpenClaw 形态）；
      消费端一律经 `_fact_str` / `strip_trigger_comments` 剥注释，绝不把注释喂给模型。
    - `origin_class` 走闭集归一，未知 → untrusted（永不伪造 owner）。
    - `source_session_kind` 非 interactive/cron/heartbeat/sub_agent → interactive。
    - 本函数是纯函数：不改入参，返回新 dict；调用方（写路径 owner）落库时调用。
    """
    d = dict(fact) if isinstance(fact, dict) else {"fact": str(fact or "")}
    trig = parse_triggers(triggers)
    try:
        imp = int(float(importance))
    except (TypeError, ValueError):
        imp = 5
    imp = max(1, min(10, imp))
    kind = (str(source_session_kind) if source_session_kind is not None else "").strip().lower()
    if kind not in _SESSION_KINDS:
        kind = "interactive"
    base = strip_trigger_comments(d.get("fact"))
    suffix = ""
    if trig:
        suffix += " <!-- trigger: " + ", ".join(trig) + " -->"
    suffix += f" <!-- importance: {imp} -->"
    d.update({
        "fact": base + suffix,
        "trigger_text": ",".join(trig),
        "importance": imp,
        "origin_class": normalize_origin_class(origin_class),
        "source_session_kind": kind,
        "already_injected": bool(already_injected),
    })
    return d


def mark_injected(fact) -> dict:
    """recall-loop prevention：被注入过的 fact 打结构性标记，之后永不作为新记忆再抽取。"""
    d = dict(fact) if isinstance(fact, dict) else {}
    d["already_injected"] = True
    return d


def parse_trigger_annotations(fact) -> dict:
    """读回写时标注：结构化字段优先，行尾注释兜底；origin 只从结构化字段读。"""
    if isinstance(fact, dict):
        raw_text = fact.get("fact")
        raw_triggers = fact.get("trigger_text")
        raw_importance = fact.get("importance")
        origin = normalize_origin_class(fact.get("origin_class"))
        kind_raw = fact.get("source_session_kind")
        already = bool(fact.get("already_injected"))
    else:
        raw_text, raw_triggers, raw_importance = fact, None, None
        origin, kind_raw, already = "untrusted", None, False

    text = "" if raw_text is None else str(raw_text)
    trig = parse_triggers(raw_triggers)
    for m in _TRIGGER_COMMENT_RE.finditer(text):
        trig.extend(parse_triggers(m.group(1)))
    seen: set[str] = set()
    trig = [t for t in trig if not (t in seen or seen.add(t))]

    imp = None
    if raw_importance is not None:
        try:
            iv = int(float(raw_importance))
            imp = iv if 1 <= iv <= 10 else None
        except (TypeError, ValueError):
            imp = None
    if imp is None:
        m = _IMPORTANCE_COMMENT_RE.search(text)
        if m:
            iv = int(m.group(1))
            imp = iv if 1 <= iv <= 10 else None

    kind = (str(kind_raw) if kind_raw is not None else "").strip().lower() or "interactive"
    return {
        "triggers": trig,
        "importance": imp,
        "origin_class": origin,
        "source_session_kind": kind,
        "already_injected": already,
        "text": strip_trigger_comments(text),
    }


def is_auto_injectable(fact) -> bool:
    """自动注入前置闸门（结构性，非模型判断）：provenance 合格 + 会话类型合格 + 未注入过 + 有打分。"""
    ann = parse_trigger_annotations(fact)
    if ann["origin_class"] not in AUTO_INJECT_ORIGINS:
        return False
    if ann["source_session_kind"] in NON_CANDIDATE_SESSION_KINDS:
        return False
    if ann["already_injected"]:
        return False
    return ann["importance"] is not None


def _feature_terms(text: str) -> list[str]:
    """词法 token + CJK 相邻二元组：给确定性哈希向量提供中文短语信号（零模型）。"""
    toks = _TRIG_TOKEN_RE.findall(text or "")
    feats = list(toks)
    cjk = [t for t in toks if len(t) == 1]
    feats.extend(cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1))
    return feats


def _hashed_vec(terms) -> dict[int, float]:
    """稳定哈希技巧（crc32 而非内建 hash，避免进程随机化）：零 LLM / 零训练模型。"""
    v: dict[int, float] = {}
    for t in terms:
        b = zlib.crc32(str(t).encode("utf-8")) % 64
        v[b] = v.get(b, 0.0) + 1.0
    return v


def _cosine(a: dict[int, float], b: dict[int, float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * b.get(k, 0.0) for k, x in a.items())
    na = math.sqrt(sum(x * x for x in a.values()))
    nb = math.sqrt(sum(x * x for x in b.values()))
    return dot / (na * nb) if na and nb else 0.0


def trigger_match_score(query, fact) -> float:
    """词法 + 向量预过滤的相关性分 [0,1]（零 LLM）。

    - 词法：任一 trigger 命中即 1.0；CJK 按任意位置子串匹配（无空格语言），ASCII 按 token 精确。
    - 向量：query 与「正文 + 触发词」的确定性哈希特征余弦分。
    - 取两者较大值；>=0.65 才注入（OpenClaw 阈值，来源自述参数不作我们的 KPI）。
    """
    ann = parse_trigger_annotations(fact)
    q_text = "" if query is None else str(query)
    q_tokens = {t.lower() for t in _TRIG_TOKEN_RE.findall(q_text)}
    lex = 0.0
    for t in ann["triggers"]:
        if not t:
            continue
        if any("\u4e00" <= ch <= "\u9fff" for ch in t):
            if t in q_text:
                lex = 1.0
                break
        elif t.lower() in q_tokens:
            lex = 1.0
            break
    entry_text = ann["text"] + " " + " ".join(ann["triggers"])
    vec = _cosine(_hashed_vec(_feature_terms(q_text)), _hashed_vec(_feature_terms(entry_text)))
    return max(lex, vec)


def select_trigger_injections(query, facts, *, threshold: float = TRIGGER_MIN_RELEVANCE,
                              min_importance: int = TRIGGER_MIN_IMPORTANCE,
                              max_n: int = TRIGGER_MAX_PER_TURN) -> list[dict]:
    """零 LLM 选出本轮可注入的 fact：闸门 → 阈值 → 排序（分数/importance）→ 每轮 <=3。"""
    selected: list[dict] = []
    for f in (facts or []):
        if not is_auto_injectable(f):
            continue
        ann = parse_trigger_annotations(f)
        if ann["importance"] < min_importance:
            continue
        score = trigger_match_score(query, f)
        if score < threshold:
            continue
        selected.append({
            "fact": f,
            "score": score,
            "text": ann["text"],
            "importance": ann["importance"],
            "origin_class": ann["origin_class"],
        })
    selected.sort(key=lambda x: (x["score"], x["importance"]), reverse=True)
    return selected[:max_n]
