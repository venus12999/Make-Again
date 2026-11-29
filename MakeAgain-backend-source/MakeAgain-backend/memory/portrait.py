"""画像增量合并:聊天积累的新事实定期合并进画像,让画像随对话演进。

触发策略(零新表、零迁移):
- 以最新 user 画像的 updated_at 为水位线；任务C 起默认按双阈值触发：
  待合并记忆 token 达 portrait_merge_token_budget(1024) 或空闲达
  portrait_merge_idle_hours(1h) 即合并；旧 portrait_merge_every 条数信号保留作回退臂，
  PORTRAIT_MERGE_DUAL_THRESHOLD=0 可显式回退旧语义。
- 只收集 confidence >= portrait_merge_min_confidence 且 kind∈{user,object} 的 fact;
  无可用 fact 或 mock 客户端时跳过(不触发 LLM、不破坏离线确定性)。
- 用一次 fast 模型调用把累积 fact 与当前画像合并:仅填「暂未提及」、补稳定事实,
  不覆盖已确认的值、不编造。

【WP-C 内核替换】开关 USE_ENTITY_PORTRAIT 默认关闭：
- 关闭时 merge_if_due 逐字节走 _baseline_merge_if_due（基线原文），可被
  `git show cde75f8:MakeAgain-backend/memory/portrait.py` 做 oracle 比对；
- 开启时改用 evidence-grounded Observation（hindsight observations.py 单文件复制）
  + graphiti extract_attributes() HARD RULES（抗幻觉），并接进实体图双向链接。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from enum import Enum

from pydantic import BaseModel, Field, computed_field, field_validator
from sqlalchemy import select

from config import get_settings
from memory import store
from memory.facts import FASTPATH_MAX_N, fastpath_enabled, select_fast_facts
from memory.models import Portrait

logger = logging.getLogger(__name__)

_MERGE_SYSTEM = (
    "你是「重逢」的记忆整理助手。根据现有画像与聊天中累积的稳定事实,输出合并后的画像 JSON。"
)

# 视为「未提及」的占位,可被新事实填充
_PLACEHOLDERS = {"暂未提及", "", None}


# ==================== 任务C：画像合并触发双阈值（token 预算 / 空闲时间） ====================
# 来源 docs/PERSONAL_ASSISTANT_MEMORY_SURVEY2.md §4.3：
#   memobase（README 2026-01-11 → 0.7）「buffer 达 1024 token 或空闲 1h 即 flush」，
#   「固定 3 次 LLM 调用」作成本上限；OpenClaw 按召回价值晋升而非固定条数（同文档 §3/表D）。
# 落地口径（全部可离线复现，零新表、零迁移）：
#   max(token_ratio, idle_ratio, count_ratio) >= 1 即合并
#   token_ratio = 水位线后待合并记忆的估算 token / portrait_merge_token_budget（默认1024）
#   idle_ratio  = 距上次 user 画像 updated_at 的空闲秒数 / (portrait_merge_idle_hours*3600)（默认1h）
#   count_ratio = 水位线后记忆条数 / portrait_merge_every（旧条数信号仅作回退/兼容，不删）
# 「max 双条件」按归一化比率实现：token 或 idle 任一达标即触发；条数臂保留使旧开关
# 语义与既有调用方（含 admin_cli / memory_v2_sim / cde75f8 oracle）逐字节可用。
_FALSY = {"0", "false", "no", "off"}


def dual_threshold_enabled() -> bool:
    """PORTRAIT_MERGE_DUAL_THRESHOLD：默认开；显式 0/false/no/off 回退旧固定条数触发。"""
    import os
    return (os.getenv("PORTRAIT_MERGE_DUAL_THRESHOLD", "1") or "").strip().lower() not in _FALSY


def _pending_tokens(recent: list) -> int:
    """水位线后待合并记忆的 token 估算。复用 context_compaction.estimate_tokens
    （中文 1 字≈1 token，英文 chars/4），不另造 token 计数口径。"""
    from memory.context_compaction import estimate_tokens
    return sum(estimate_tokens({"content": str(getattr(m, "content", "") or "")}) for m in recent)


def _idle_seconds(updated_at: datetime, now: datetime | None = None) -> float:
    """距上次画像合并的空闲秒数；naive/aware datetime 统一按 UTC 比较，负值钳 0。"""
    if now is None:
        now = datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    then = updated_at
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return max(0.0, (now - then).total_seconds())


def _merge_due(db, user_id: str, updated_at: datetime | None, recent: list | None = None) -> tuple[bool, dict]:
    """返回 (是否达合并阈值, 三路信号明细)。

    双阈值关 → len(recent) >= portrait_merge_every（旧语义逐字节等价）。
    双阈值开 → max(token/idle/count 归一化比率) >= 1；任何一个估算异常都回退旧条数判定，
    绝不因阈值计算崩掉画像合并链路。
    """
    s = get_settings()
    if recent is None:
        recent = store.list_memories(db, user_id, since=updated_at)
    details: dict = {"recent": len(recent), "dual": dual_threshold_enabled()}
    if not details["dual"]:
        due = len(recent) >= s.portrait_merge_every
        details["reason"] = "legacy_count"
        return due, details
    try:
        budget = max(1, int(s.portrait_merge_token_budget))
        idle_limit = max(1.0, float(s.portrait_merge_idle_hours) * 3600.0)
        every = max(1, int(s.portrait_merge_every))
        tokens = _pending_tokens(recent)
        idle = _idle_seconds(updated_at) if updated_at is not None else 0.0
        ratios = {
            "token": tokens / budget,
            "idle": idle / idle_limit,
            "count": len(recent) / every,
        }
        details.update(tokens=tokens, token_budget=budget, idle_seconds=round(idle, 3),
                       idle_limit_seconds=idle_limit)
        details["ratios"] = {k: round(v, 4) for k, v in ratios.items()}
        due = max(ratios.values()) >= 1.0
        details["reason"] = max(ratios, key=ratios.get) if due else "below_all"
        return due, details
    except Exception:  # noqa: BLE001 - 估算失败不能阻断画像合并
        logger.warning("portrait dual-threshold estimation failed; fallback to legacy count", exc_info=True)
        details["reason"] = "exception_fallback_count"
        return len(recent) >= s.portrait_merge_every, details


def _llm_budget_remaining() -> int:
    """单次画像合并的 LLM 调用硬上限（memobase 固定 3 次成本上限，默认 3）。"""
    s = get_settings()
    try:
        return max(0, int(s.portrait_merge_llm_max_calls))
    except (TypeError, ValueError):
        return 3


def _merge_chat_json(client, current: dict, facts: list[str], *, hard_rules: bool = False):
    """双阈值臂唯一的合并 LLM 入口：最多调用 portrait_merge_llm_max_calls 次，
    拿到合法 dict 立即返回；上限为 0 时零调用返回 None。基线臂仍各自直调（逐字节回退）。"""
    prompt = _merge_prompt_with_hard_rules(current, facts) if hard_rules else _merge_prompt(current, facts)
    for _ in range(_llm_budget_remaining()):
        parsed, _ = client.chat_json(
            [{"role": "system", "content": _MERGE_SYSTEM},
             {"role": "user", "content": prompt}],
            temperature=0.2, model=client.settings.llm_fast_model,
        )
        if parsed and isinstance(parsed, dict):
            return parsed
    return None


# ==================== 基线原文（开关关闭时的 oracle 路径，逐字未改） ====================
def _portrait_text(d: dict) -> str:
    if not d:
        return "(空)"
    return "\n".join(f"- {k}: {v}" for k, v in d.items() if v)


def _user_updated_at(db, user_id: str) -> datetime | None:
    row = db.execute(
        select(Portrait)
        .where(Portrait.user_id == user_id, Portrait.kind == "user")
        .order_by(Portrait.updated_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    return row.updated_at if row else None


def _collect_facts(db, user_id: str, since: datetime, limit: int = 40) -> list[str]:
    """取 since 之后、带高置信 user/object 事实的记忆,返回去重后的 fact 文本列表。"""
    s = get_settings()
    min_conf = s.portrait_merge_min_confidence
    seen: set[str] = set()
    out: list[str] = []
    for m in store.list_memories(db, user_id, since=since):
        for f in (m.facts or []):
            if not isinstance(f, dict):
                continue
            if f.get("kind") not in ("user", "object"):
                continue
            conf = f.get("confidence")
            if conf is not None:
                try:
                    if float(conf) < min_conf:
                        continue
                except (TypeError, ValueError):
                    # 不可解析的置信度按 0 处理,不进入画像合并。
                    continue
            text = str(f.get("fact") or "").strip()
            if text and text not in seen:
                seen.add(text)
                out.append(text)
                if len(out) >= limit:
                    return out
    return out


def _merge_prompt(current: dict, facts: list[str]) -> str:
    return (
        f"现有画像:\n{_portrait_text(current)}\n\n"
        "新累积的稳定事实(均为用户 / 思念对象相关信息):\n"
        + "\n".join(f"- {f}" for f in facts)
        + "\n\n请输出合并后的画像 JSON:保留现有画像里已确认的信息,把「暂未提及」的字段用新事实填上,"
          "补入新的稳定事实;不要删除或改写已确认的值,不要编造。只输出 JSON 对象本身。"
    )


def _baseline_merge_if_due(db, user_id: str, client) -> bool:
    """cde75f8 基线 merge_if_due 原文（开关关闭时逐字节执行此函数）。"""
    s = get_settings()
    if getattr(client, "mock", False):
        return False
    updated_at = _user_updated_at(db, user_id)
    if updated_at is None:
        return False  # 尚无画像(未做访谈),不自动建画像
    recent = store.list_memories(db, user_id, since=updated_at)
    if not _merge_due(db, user_id, updated_at, recent=recent)[0]:
        return False
    facts = _collect_facts(db, user_id, since=updated_at)
    if not facts:
        return False

    current = store.get_portrait(db, user_id, "user")
    if dual_threshold_enabled():
        parsed = _merge_chat_json(client, current, facts)  # 双阈值臂：受 LLM 调用上限约束
    else:
        parsed, _ = client.chat_json(
            [{"role": "system", "content": _MERGE_SYSTEM},
             {"role": "user", "content": _merge_prompt(current, facts)}],
            temperature=0.2, model=client.settings.llm_fast_model,
        )
    if not parsed or not isinstance(parsed, dict):
        return False

    merged = dict(current or {})
    for k, v in parsed.items():
        if not v:
            continue
        # 已有非占位值且 LLM 想改写 → 不覆盖,保护已确认信息
        if k in merged and merged[k] not in _PLACEHOLDERS and merged[k] != v:
            continue
        merged[k] = v
    store.upsert_portrait(db, user_id, "user", merged, status="draft")
    return True


# ==================== hindsight observations.py 单文件复制（evidence-grounded） ====================
# 来源：hindsight observations.py（gh api 实读，见 work/r4_hindsight_observations_raw.txt）
# 只取 Observation / ObservationEvidence / Trend / compute_trend 四个结构，零服务依赖。
class Trend(str, Enum):
    STABLE = "stable"
    STRENGTHENING = "strengthening"
    WEAKENING = "weakening"
    NEW = "new"
    STALE = "stale"


class ObservationEvidence(BaseModel):
    """单条证据：必须含原消息的逐字 quote，保证画像可溯源。"""

    memory_id: str = Field(description="ID of the memory unit this evidence comes from")
    quote: str = Field(description="Exact quote from the memory supporting the observation")
    relevance: str = Field(default="", description="Brief explanation of how this quote supports the observation")
    timestamp: datetime = Field(description="When the source memory was created")

    @field_validator("timestamp", mode="before")
    @classmethod
    def ensure_timezone_aware(cls, v: datetime | str | None) -> datetime:
        if v is None:
            return datetime.now(timezone.utc)
        if isinstance(v, str):
            v = datetime.fromisoformat(v.replace("Z", "+00:00"))
        if isinstance(v, datetime):
            if v.tzinfo is None:
                return v.replace(tzinfo=timezone.utc)
            return v
        raise ValueError(f"Invalid timestamp type: {type(v)}")


class Observation(BaseModel):
    title: str = Field(description="Short summary title for the observation (5-10 words)")
    content: str = Field(description="The observation content - detailed explanation of what we believe to be true")
    evidence: list[ObservationEvidence] = Field(default_factory=list, description="Supporting evidence with quotes")
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc), description="When this observation was first created"
    )

    @field_validator("created_at", mode="before")
    @classmethod
    def ensure_created_at_timezone_aware(cls, v: datetime | str | None) -> datetime:
        if v is None:
            return datetime.now(timezone.utc)
        if isinstance(v, str):
            v = datetime.fromisoformat(v.replace("Z", "+00:00"))
        if isinstance(v, datetime):
            if v.tzinfo is None:
                return v.replace(tzinfo=timezone.utc)
            return v
        raise ValueError(f"Invalid created_at type: {type(v)}")

    @computed_field
    @property
    def trend(self) -> Trend:
        return compute_trend(self.evidence)

    @computed_field
    @property
    def evidence_span(self) -> dict[str, str | None]:
        if not self.evidence:
            return {"from": None, "to": None}
        timestamps = [e.timestamp for e in self.evidence]
        return {"from": min(timestamps).isoformat(), "to": max(timestamps).isoformat()}

    @computed_field
    @property
    def evidence_count(self) -> int:
        return len(self.evidence)


def compute_trend(evidence: list[ObservationEvidence], now: datetime | None = None,
                  recent_days: int = 30, old_days: int = 90) -> Trend:
    """从证据时间分布算法计算趋势（无 LLM、无幻觉）。"""
    if now is None:
        now = datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if not evidence:
        return Trend.STALE
    recent_cutoff = now - timedelta(days=recent_days)
    old_cutoff = now - timedelta(days=old_days)

    def normalize_ts(ts: datetime) -> datetime:
        return ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)

    recent = [e for e in evidence if normalize_ts(e.timestamp) > recent_cutoff]
    old = [e for e in evidence if normalize_ts(e.timestamp) < old_cutoff]
    middle = [e for e in evidence if old_cutoff <= normalize_ts(e.timestamp) <= recent_cutoff]
    if not recent:
        return Trend.STALE
    if not old and not middle:
        return Trend.NEW
    recent_density = len(recent) / recent_days if recent_days > 0 else 0
    older_period = old_days - recent_days
    older_density = (len(old) + len(middle)) / older_period if older_period > 0 else 0
    if older_density == 0:
        return Trend.NEW
    ratio = recent_density / older_density
    if ratio > 1.5:
        return Trend.STRENGTHENING
    if ratio < 0.5:
        return Trend.WEAKENING
    return Trend.STABLE


def build_observation(title: str, content: str, evidence: list[dict],
                      created_at: datetime | None = None) -> dict:
    """构造 evidence-grounded 画像条目（返回 JSON 可序列化 dict）。"""
    obs = Observation(
        title=title,
        content=content,
        evidence=[ObservationEvidence(**e) for e in evidence],
        **({"created_at": created_at} if created_at is not None else {}),
    )
    return obs.model_dump(mode="json")


# ==================== graphiti extract_attributes HARD RULES（抗幻觉） ====================
# 来源：graphiti prompts extract_attributes():384-468（gh api 实读，见 work/r4_extract_edges_raw.txt L199-257）
_GRAPHITI_HARD_RULES = """\
HARD RULES — violating any of these is a failure:

1. Each attribute value MUST be one of:
   (a) a clean value copied or directly normalized from the FACT,
   (b) the existing value already in EXISTING ATTRIBUTES (preserved unchanged), or
   (c) null / omitted, when neither (a) nor (b) applies.

2. NEVER write reasoning, justification, or commentary into any field. Specifically:
   - NEVER include parenthetical explanations like "(implied by ...)", "(Context: ...)",
     "(not explicitly stated ...)", "(based on ...)".
   - NEVER include first-person or deliberative phrases like "I should...", "However...",
     "Sticking to...", "Since no...", "the instruction is to...", "must be kept...".
   - NEVER list alternatives or candidates inside one field ("X, or Y, or maybe Z").
   - NEVER explain why a value is null. If unknown, set the field to null and stop.

3. Each attribute schema description tells you the FORMAT a real value should take. The
   description text is NEVER itself a value. NEVER copy schema description text into the field.

4. The literal strings "null", "N/A", "Not specified", "unknown", "none", "not provided",
   or any sentence describing absence are NOT valid values. If no value is supported by
   the FACT, set the field to null (or omit it) — do not write a sentence.

5. Each attribute value must be a short, well-formed instance of the type the field
   describes. If you cannot produce a clean value of that type from the FACT, the field is null.

6. Preserve existing attribute values unless the FACT explicitly provides a new value.

不得编造：任何在 FACT 与 EXISTING ATTRIBUTES 中都找不到依据的值，必须置 null 或省略。
"""


def _merge_prompt_with_hard_rules(current: dict, facts: list[str]) -> str:
    """基线 _merge_prompt + graphiti HARD RULES（仅开关开启时走）。"""
    return _merge_prompt(current, facts) + "\n\n" + _GRAPHITI_HARD_RULES


# ==================== 开关与 R2 接口 ====================
_ENABLED_VALUES = {"1", "true", "yes", "on"}


def entity_portrait_enabled() -> bool:
    """USE_ENTITY_PORTRAIT 开关：os.getenv，默认关闭。"""
    import os
    return (os.getenv("USE_ENTITY_PORTRAIT") or "").strip().lower() in _ENABLED_VALUES


def link_facts(facts: list[dict], **kwargs) -> list[dict]:
    """R2 遗留接口：extract_turn 产出的 facts 里 linked_memory_ids 恒为空，
    lead 在 extract 路径调用本接口即可按实体图回填真实关联 id。
    实现在 memory.entity_graph（sqlite-vec 实体图），此处做稳定 re-export。"""
    from memory.entity_graph import link_facts as _link_facts
    return _link_facts(facts, **kwargs)


def _collect_fact_records(db, user_id: str, since: datetime, limit: int = 40) -> list[dict]:
    """带证据的 fact 收集：每条带原消息 id、逐字 quote、时间戳（供 Observation 溯源）。"""
    s = get_settings()
    min_conf = s.portrait_merge_min_confidence
    seen: set[str] = set()
    out: list[dict] = []
    for m in store.list_memories(db, user_id, since=since):
        content = str(m.content or "")
        ts = m.ts.replace(tzinfo=timezone.utc) if m.ts is not None and m.ts.tzinfo is None else m.ts
        for f in (m.facts or []):
            if not isinstance(f, dict):
                continue
            if f.get("kind") not in ("user", "object"):
                continue
            conf = f.get("confidence")
            if conf is not None:
                try:
                    if float(conf) < min_conf:
                        continue
                except (TypeError, ValueError):
                    continue
            text = str(f.get("fact") or "").strip()
            if not text or text in seen:
                continue
            seen.add(text)
            idx = content.find(text)
            quote = content[max(0, idx - 20): idx + len(text) + 20] if idx >= 0 else content[:200]
            out.append({
                "fact": text,
                "memory_id": str(m.id),
                "quote": quote,
                "timestamp": ts,
                "linked_memory_ids": list(f.get("linked_memory_ids") or []),
            })
            if len(out) >= limit:
                return out
    return out


def _is_supported(value, fact_texts: list[str], current: dict) -> bool:
    """graphiti 规则 (a)/(b)/(c) 的确定性执行：只接受 fact 里逐字出现的、
    或画像里已有的值；推理/编造/null 文案一律拒绝。"""
    if value is None or value == "":
        return True
    s = str(value).strip()
    if not s or s.lower() in {"null", "n/a", "not specified", "unknown", "none", "not provided"}:
        return False
    for fact in fact_texts:
        if s in fact or (len(fact) >= 2 and fact in s):
            return True
    return any(s == str(v) for v in (current or {}).values())


def _entity_merge_if_due(db, user_id: str, client) -> bool:
    """开关开启路径：evidence-grounded 画像合并 + 抗幻觉 + 实体图回填。"""
    s = get_settings()
    if getattr(client, "mock", False):
        return False
    updated_at = _user_updated_at(db, user_id)
    if updated_at is None:
        return False
    recent = store.list_memories(db, user_id, since=updated_at)
    if not _merge_due(db, user_id, updated_at, recent=recent)[0]:
        return False
    records = _collect_fact_records(db, user_id, since=updated_at)
    if not records:
        return False

    current = store.get_portrait(db, user_id, "user")
    facts = [r["fact"] for r in records]
    if dual_threshold_enabled():
        parsed = _merge_chat_json(client, current, facts, hard_rules=True)  # 双阈值臂：受 LLM 调用上限约束
    else:
        parsed, _ = client.chat_json(
            [{"role": "system", "content": _MERGE_SYSTEM},
             {"role": "user", "content": _merge_prompt_with_hard_rules(current, facts)}],
            temperature=0.2, model=client.settings.llm_fast_model,
        )
    if not parsed or not isinstance(parsed, dict):
        return False

    merged = dict(current or {})
    for k, v in parsed.items():
        if not v:
            continue
        if not _is_supported(v, facts, current):
            continue  # graphiti HARD RULES：无依据即不写入（抗幻觉）
        if k in merged and merged[k] not in _PLACEHOLDERS and merged[k] != v:
            continue
        merged[k] = v

    # hindsight Observation：画像条目带 evidence quote + timestamp + 计算出的 trend
    observations = []
    for r in records:
        observations.append(build_observation(
            title=r["fact"][:12],
            content=r["fact"],
            evidence=[{
                "memory_id": r["memory_id"],
                "quote": r["quote"],
                "relevance": "逐字证据，可溯源回原消息",
                "timestamp": r["timestamp"],
            }],
        ))
    merged["observations"] = observations

    # 接实体图：把 fact 的 linked_memory_ids 从恒空回填为真实关联
    try:
        from memory.entity_graph import link_facts as _link
        for idx, r in enumerate(records):
            linked = _link([r], memory_id=r["memory_id"], user_id=user_id)
            if linked and linked[0].get("linked_memory_ids"):
                observations[idx]["linked_memory_ids"] = linked[0]["linked_memory_ids"]
        merged["observations"] = observations
    except Exception:
        pass  # 实体图失败不影响画像合并

    store.upsert_portrait(db, user_id, "user", merged, status="draft")
    return True


def merge_if_due(db, user_id: str, client) -> bool:
    """达到阈值则把新事实合并进 user 画像;返回是否执行了合并。

    开关 USE_ENTITY_PORTRAIT 默认关闭：关闭时逐字节走基线 _baseline_merge_if_due；
    开启时走 evidence-grounded + 抗幻觉 + 实体双向链接的 _entity_merge_if_due。
    两条路径共用任务C 双阈值触发（PORTRAIT_MERGE_DUAL_THRESHOLD 默认开，显式 0 回退条数）。
    """
    if not entity_portrait_enabled():
        return _baseline_merge_if_due(db, user_id, client)
    return _entity_merge_if_due(db, user_id, client)


# ==================== USE_FACT_FASTPATH：事实即时固化（零新表、零迁移） ====================
# D-089 改动1：普通聊天抽取后，高置信 user/object fact 除进 Candidate 外，同步固化一份
# 「快速事实」供下一轮 _context_block 注入，绕开确认 + 攒 N 条合并画像的慢路径。
# 落点复用现有 portraits 表：kind="fast_facts"，content={"items": [fact文本, ...]}，
# 不改 models.py / store.py / 任何迁移；与 user/object 画像互不覆盖、互不渲染。
# 用户控制权不变：Candidate 确认流照常跑，快速事实只是旁路增强，不替代确认。
FAST_FACTS_KIND = "fast_facts"
_FAST_FACTS_FIELD = "items"


def _fast_scope_id(db, companion_id: str | None = None) -> str | None:
    """快速事实按 Journey 隔离：显式 companion_id 优先，否则读请求作用域 db.info。"""
    if companion_id is not None:
        return companion_id
    info = getattr(db, "info", None)
    return info.get("companion_id") if isinstance(info, dict) else None


def get_fast_facts(db, user_id: str, *, companion_id: str | None = None) -> list[str]:
    """读取下一轮要注入的快速事实。开关关 / 无记录 / 任何异常都返回 []。"""
    if not fastpath_enabled():
        return []
    try:
        content = store.get_portrait(
            db, user_id, FAST_FACTS_KIND, companion_id=_fast_scope_id(db, companion_id))
        items = (content or {}).get(_FAST_FACTS_FIELD) or []
        if not isinstance(items, (list, tuple)):
            return []
        return [str(x).strip() for x in items if str(x).strip()][:FASTPATH_MAX_N]
    except Exception:  # noqa: BLE001 - 注入旁路，失败绝不打断对话
        logger.warning("get_fast_facts failed; fallback to []", exc_info=True)
        return []


def upsert_fast_facts(db, user_id: str, facts, *, companion_id: str | None = None,
                      max_n: int | None = None) -> list[str]:
    """把高置信 user/object fact 同步固化进快速事实画像（旁路，失败 swallow）。

    返回固化后的当前列表。开关关闭时零 IO 直接返回 []——后台写入链路与本功能接线前
    逐字节一致；任何落库异常都吞掉并 rollback，绝不破坏已完成的记忆落库。
    """
    if not fastpath_enabled():
        return []
    cap = max_n or FASTPATH_MAX_N
    picked = select_fast_facts(facts, max_n=cap)
    if not picked:
        return []
    try:
        cid = _fast_scope_id(db, companion_id)
        current = store.get_portrait(
            db, user_id, FAST_FACTS_KIND, companion_id=cid)
        merged = [str(x).strip() for x in (current.get(_FAST_FACTS_FIELD) or []) if str(x).strip()]
        seen = set(merged)
        for text in picked:
            if text not in seen:
                merged.append(text)
                seen.add(text)
        merged = merged[-cap:]
        store.upsert_portrait(
            db, user_id, FAST_FACTS_KIND, {_FAST_FACTS_FIELD: merged},
            status="draft", companion_id=cid)
        return merged
    except Exception:  # noqa: BLE001 - 旁路增强永不破坏已落库记忆
        logger.warning("upsert_fast_facts failed; fallback to baseline", exc_info=True)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return []
