"""长对话上下文压缩（从 PI compaction.ts 移植，MIT，2026；docs/CONTEXT_REUSE_PLAN.md）。

核心算法逐字移植自 earendil-works/pi 的纯函数实现：
- token 估算 chars/4（保守高估）
- 从最新往前找切点，绝不在 toolResult 切
- 结构化摘要 + UPDATE 合并上次摘要
- CompactionEntry{summary, first_kept_entry_id, tokens_before}
- 失败保护（error/length 不落库）、摘要不调工具

改造点（复用而非照搬）：
- TS → Python
- 摘要格式中文化，适配情感陪伴（保留关系/情绪/事实，而非代码任务的 file paths）
- 存储用我们的 SQLite（context_compactions 表），不用 PI 的 session 文件格式

开关 USE_CONTEXT_COMPACTION 默认开启（D-071 A/B 决策：开臂事实保留率 3/3 稳定、
关臂 2/3 压线不稳定；显式设 USE_CONTEXT_COMPACTION=0 可关闭回退，零影响）。
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text

logger = logging.getLogger(__name__)

# 默认参数（PI: reserveTokens=16384, keepRecentTokens=20000；我们小模型按比例缩小）
DEFAULT_RESERVE_TOKENS = int(os.getenv("COMPACTION_RESERVE_TOKENS", "1200"))
DEFAULT_KEEP_RECENT_TOKENS = int(os.getenv("COMPACTION_KEEP_RECENT_TOKENS", "2000"))
DEFAULT_CONTEXT_WINDOW = int(os.getenv("COMPACTION_CONTEXT_WINDOW", "6000"))

# R1（2026-11-24）摘要调用 max_tokens：原硬编码 1500 在本机 opencode-go hy4
# （reasoning 模型）长对话摘要输入下被 reasoning 吃满 → content 空 → SUMMARY_EMPTY，
# 3 次重试仍空 → 开臂压缩从未真正生效（D-073 H4 100 轮真跑发现）。
# 复现证据 work/_repro_summary_empty.py（synthetic-handwritten + 真 hy4，非 8000 HTTP）：
#   输入 prompt≈949（40 轮对话）：mt=1500/2000/3000 各 0/2 非空，4000 1/2，5000 1/2，6000 2/2，8000 2/2；
#   输入 prompt≈1174（带累积 previous_summary）：mt≤5000 全 0/2，6000 1/2，8000 2/2（content_len 2202/2210）。
# 取 8000 = 本次实测唯一在两种输入下 2/2 都拿到非空摘要的值；key 文件
# RECOMMENDED_MAX_TOKENS=2000 只是短输入基线（H4 mt=2000 len=477），长摘要下已被实测推翻。
# 环境变量可覆盖以便调参，语义（3 次重试 + SUMMARY_EMPTY/MALFORMED/TOO_SHORT 逐字节回退）不变。
COMPACTION_SUMMARY_MAX_TOKENS = int(os.getenv("COMPACTION_SUMMARY_MAX_TOKENS", "8000"))

# D-083（压缩 token 上升根因修复）：旧摘要只读注入——不参与触发判定、不喂给 summarizer，
# 新摘要 = 旧摘要 + 增量段（确定性合并，不让模型"复述旧摘要"），并设字数上界防止滚雪球。
# 对标 Codex 保留预算 / Claude 窗口比例的 SQLite 最简版；默认 2000 字，env 可覆盖调参。
# 注意：这只是"防单调膨胀"的上界，具体取值属调参，须按真跑结果再定，不宣称是最优值。
COMPACTION_SUMMARY_MAX_CHARS = int(os.getenv("COMPACTION_SUMMARY_MAX_CHARS", "2000"))


def compaction_enabled() -> bool:
    # D-071：默认开（A/B 真门禁：开臂 3/3 稳定 vs 关臂 2/3 压线）；显式 =0 可关闭回退。
    return os.getenv("USE_CONTEXT_COMPACTION", "1").strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class CompactionEntry:
    id: str
    session_id: str
    summary: str
    first_kept_id: str          # 从第几条消息开始保留原文（之前的压缩掉）
    tokens_before: int
    created_at: str
    usage: dict | None = None
    details: dict | None = None


@dataclass
class CutPointResult:
    first_kept_index: int       # 开始保留的消息 index
    turn_start_index: int = -1  # split turn 时的 turn 起点
    is_split_turn: bool = False


# ---------------- token 估算（PI: estimateTokens, chars/4）----------------

def estimate_tokens(message: dict) -> int:
    """PI 用 chars/4 保守高估。中文字符按1字符算（中文1字≈1token，chars/4 对中文偏小，故中文按每字1token）。"""
    role = message.get("role", "")
    content = message.get("content", "")
    chars = 0
    if isinstance(content, str):
        chars = len(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    chars += len(block.get("text", ""))
                elif block.get("type") == "thinking":
                    chars += len(block.get("thinking", ""))
                elif block.get("type") == "toolCall":
                    chars += len(block.get("name", "")) + len(json.dumps(block.get("arguments", {}), ensure_ascii=False))
    # 中文占比高时按每字1token估计（hy4 中文 tokenizer 大致如此），英文按 chars/4
    zh = sum(1 for c in str(content) if "\u4e00" <= c <= "\u9fff")
    if zh > 0:
        return max(1, zh + (chars - zh) // 4)
    return max(1, math.ceil(chars / 4))


def estimate_context_tokens(messages: list[dict]) -> int:
    return sum(estimate_tokens(m) for m in messages)


def should_compact(context_tokens: int, context_window: int = DEFAULT_CONTEXT_WINDOW,
                   reserve_tokens: int = DEFAULT_RESERVE_TOKENS) -> bool:
    """PI: contextTokens > contextWindow - reserveTokens"""
    return context_tokens > context_window - reserve_tokens


# ---------------- 切点（PI: findCutPoint）----------------

def _is_cut_point(message: dict) -> bool:
    """有效切点：user/assistant；绝不在 toolResult 切（工具结果必须跟调用在一起）。"""
    return message.get("role") in {"user", "assistant", "system", "custom"}


def find_cut_point(messages: list[dict], keep_recent_tokens: int = DEFAULT_KEEP_RECENT_TOKENS) -> CutPointResult:
    """从最新往前累加 token，到预算后找最近有效切点。"""
    if not messages:
        return CutPointResult(first_kept_index=0)
    accumulated = 0
    cut_index = 0
    for i in range(len(messages) - 1, -1, -1):
        mt = estimate_tokens(messages[i])
        if mt == 0:
            continue
        accumulated += mt
        if accumulated >= keep_recent_tokens:
            # 找 >= i 的最近有效切点
            candidates = [j for j in range(i, len(messages)) if _is_cut_point(messages[j])]
            cut_index = candidates[0] if candidates else 0
            break
    # D-081：事件分段切点（AIRI/plast-mem 移植）——在 token 预算附近选话题边界分最高的点，
    # 避免 PI 的"最近有效切点"切在话题中间。
    # 真实验证：离线边界分 3 场景 2 提升（work/airi_compare.json）+ 开臂事实门禁 3/3 GATE PASS。
    # 默认开（显式 USE_EVENT_SEGMENTATION=0 可关闭回退到原 PI 切点）；失败时逐字节回退。
    if os.getenv("USE_EVENT_SEGMENTATION", "1").strip().lower() in {"1", "true", "yes", "on"}:
        try:
            from memory import airi_patterns as ap
            event_idx = ap.find_cut_point_by_event(messages, keep_recent_tokens, estimate_tokens)
            if event_idx > 0:
                cut_index = event_idx
        except Exception as exc:
            logger.warning("event segmentation cut failed, fallback to PI cut: %s", exc)

    # 是否在 turn 中间切（切点不是 user）
    is_split = cut_index > 0 and messages[cut_index].get("role") != "user"
    turn_start = -1
    if is_split:
        for j in range(cut_index - 1, -1, -1):
            if messages[j].get("role") == "user":
                turn_start = j
                break
    return CutPointResult(first_kept_index=cut_index, turn_start_index=turn_start, is_split_turn=is_split)


# ---------------- 摘要 prompt（PI 结构化格式，中文化适配情感陪伴）----------------

SUMMARY_SYSTEM = "你是对话记忆整理员。把对话压缩成一段供后续接续的结构化摘要。只输出摘要，不寒暄。"

SUMMARY_PROMPT = """下面的对话需要压缩成一段结构化摘要，供另一个 AI 接着陪伴用户时使用。

严格按此格式：

## 这段关系/话题
- 用户在经历什么（分手/丧亲/宠物离世/其他）、对象是 whom

## 用户的画像与偏好
- 已确认的称呼、身份、偏好、明确不想谈的话题

## 情绪脉络
- 用户情绪怎么变化的、现在大致在什么状态

## 已聊过的重要事实
- 具体发生的事、提到的人/物/时间（原话里的细节要保留）

## 陪伴者做过什么
- 给过的建议、承诺、下一步

## 接续要点
- 下次续聊该接住什么、避免什么

每节简明。保留原话里的具体细节（名字、日期、物品），不要泛化。"""

UPDATE_PROMPT = """下面是【新的对话片段】和【之前的摘要】。请把新信息合并进摘要，规则：
- 保留之前摘要的全部重要信息
- 加入新的事实、情绪变化、进展
- 更新情绪脉络与接续要点
- 若事实有更新/修正，用新信息覆盖旧的（注明"原本…现在…"）
- 不要编造片段里没有的内容

严格按这 6 节格式：## 这段关系/话题 / ## 用户的画像与偏好 / ## 情绪脉络 / ## 已聊过的重要事实 / ## 陪伴者做过什么 / ## 接续要点

<previous-summary>
{previous}
</previous-summary>

<new-conversation>
{conversation}
</new-conversation>
"""


def serialize_conversation(messages: list[dict]) -> str:
    lines = []
    for m in messages:
        role = "用户" if m.get("role") == "user" else ("陪伴者" if m.get("role") == "assistant" else m.get("role", ""))
        content = m.get("content", "")
        lines.append(f"{role}: {content}")
    return "\n".join(lines)


def build_summary_messages(messages_to_summarize: list[dict], previous_summary: str | None = None) -> list[dict]:
    conv = serialize_conversation(messages_to_summarize)
    if previous_summary:
        user_content = UPDATE_PROMPT.format(previous=previous_summary, conversation=conv)
    else:
        user_content = f"<conversation>\n{conv}\n</conversation>\n\n{SUMMARY_PROMPT}"
    return [{"role": "system", "content": SUMMARY_SYSTEM}, {"role": "user", "content": user_content}]


# ---------------- 摘要有界合并（D-083：不滚雪球）----------------

# 优先保留的三节：关系画像和具体事实是 D-070 事实门禁（林夏/周明远/橘子）的落点。
_SUMMARY_PRIORITY_SECTIONS = ("这段关系/话题", "用户的画像与偏好", "已聊过的重要事实")
_TRUNC_MARK = "\n\n…（摘要已截断，仅保留关键事实）"


def _is_priority_section(header: str) -> bool:
    return any(k in header for k in _SUMMARY_PRIORITY_SECTIONS)


def bound_summary(summary: str | None, max_chars: int | None = None) -> str | None:
    """把摘要压到字数上界内：优先保留关系/画像/事实三节，再补其他节，最后硬截断兜底。

    纯字符串操作、无 LLM——不让模型"复述旧摘要"是 D-083 去滚雪球的关键。
    """
    if not summary:
        return summary
    limit = max_chars if max_chars is not None else COMPACTION_SUMMARY_MAX_CHARS
    if limit <= 0 or len(summary) <= limit:
        return summary

    parts = re.split(r"(?m)^(## .+?)\s*$", summary)
    blocks: list[tuple[str, str]] = []
    preamble = parts[0].strip()
    if preamble:
        blocks.append(("## 前言", preamble))
    for i in range(1, len(parts), 2):
        header = parts[i]
        body = parts[i + 1].strip() if i + 1 < len(parts) else ""
        blocks.append((header, body))

    ordered = [b for b in blocks if _is_priority_section(b[0])] + [b for b in blocks if not _is_priority_section(b[0])]
    out = ""
    for header, body in ordered:
        block = f"{header}\n{body}" if body else header
        sep = "\n\n" if out else ""
        if len(out) + len(sep) + len(block) <= limit - len(_TRUNC_MARK):
            out += sep + block
            continue
        # 预算不够：关键节仍尽量塞入（截尾），非关键节直接丢弃；追加截断标记。
        room = limit - len(_TRUNC_MARK) - len(out) - len(sep)
        if room > 40 and _is_priority_section(header):
            out += sep + block[:room] + _TRUNC_MARK
        else:
            out += _TRUNC_MARK if out else (summary[: limit - len(_TRUNC_MARK)] + _TRUNC_MARK)
        break
    return out[:limit]


def merge_summary(old_summary: str | None, incremental: str | None) -> str | None:
    """旧摘要只读 + 新消息增量段 → 有界新摘要。

    D-083：summarizer 只看到新消息，旧摘要由这里确定性拼接，避免"摘要再摘要"把旧文本
    复述/扩张（K2 实测 summary_len 872→8932 单调涨就是这条路径）。D-070 的早期事实
    因旧摘要原文保留而继续可召回，冻结在 COMPACTION_SUMMARY_MAX_CHARS 内。
    """
    if not incremental:
        return bound_summary(old_summary) if old_summary else None
    if not old_summary:
        return bound_summary(incremental)
    merged = old_summary.rstrip() + "\n\n## 后续补充\n" + incremental.strip()
    return bound_summary(merged)


# ---------------- 压缩执行 ----------------

@dataclass
class CompactionResult:
    entry: CompactionEntry | None
    kept_messages: list[dict]
    error: str | None = None


def compact(messages: list[dict], client, session_id: str, previous_entry: CompactionEntry | None = None,
            keep_recent_tokens: int = DEFAULT_KEEP_RECENT_TOKENS) -> CompactionResult:
    """执行一次压缩：摘要旧消息 + 保留最近消息。失败时不压缩（返回 kept=全部原文）。"""
    cut = find_cut_point(messages, keep_recent_tokens)
    to_summarize = messages[:cut.first_kept_index]
    kept = messages[cut.first_kept_index:]
    if not to_summarize:
        return CompactionResult(entry=None, kept_messages=messages)

    msgs = build_summary_messages(to_summarize, previous_entry.summary if previous_entry else None)
    # hy4 偶发返回空 content（D-033 已知问题，当时用 3 次重试解决）。
    # PI 算法也有 retryAssistantCall；这里同模型最多重试 3 次，仍空才放弃压缩（逐字节回退）。
    resp = None
    summary = ""
    last_error = "SUMMARY_EMPTY"
    for _ in range(3):
        try:
            resp = client.chat(msgs, temperature=0.0, model=client.settings.llm_fast_model,
                               max_tokens=COMPACTION_SUMMARY_MAX_TOKENS)
            summary = (resp.get("content") or "").strip()
            if summary:
                break
            last_error = "SUMMARY_EMPTY"
        except Exception as exc:
            last_error = f"SUMMARY_CALL_FAILED: {str(exc)[:100]}"

    # 失败保护（PI: getSummarizationFailure）
    if not summary:
        return CompactionResult(entry=None, kept_messages=messages, error=last_error)
    if "```" in summary and "## " not in summary:
        return CompactionResult(entry=None, kept_messages=messages, error="SUMMARY_MALFORMED")
    if len(summary) < 30:
        return CompactionResult(entry=None, kept_messages=messages, error="SUMMARY_TOO_SHORT")

    entry = CompactionEntry(
        id=uuid.uuid4().hex, session_id=session_id, summary=summary,
        first_kept_id=str(cut.first_kept_index),  # 用 index 作 id（我们的消息没有独立 id）
        tokens_before=estimate_context_tokens(messages),
        created_at=datetime.now(timezone.utc).isoformat(),
        usage=resp.get("usage"),
        details={"n_summarized": len(to_summarize), "n_kept": len(kept), "is_split_turn": cut.is_split_turn},
    )
    return CompactionResult(entry=entry, kept_messages=kept)


# ---------------- 存储（SQLite，复用我们的 db）----------------

def save_entry(db, entry: CompactionEntry) -> None:
    """持久化压缩记录。

    用独立会话真提交——当前请求 session 在 managed 模式下 commit() 只 flush，
    且 api/security.py 的 get_session 不 finish，摘要若不独立提交会永远落不了库（P1 bug）。
    独立会话与原请求无事务耦合，失败 swallow（压缩记录丢失不影响主对话）。
    """
    try:
        from memory.db import _RawSessionLocal
        d = _RawSessionLocal()
        try:
            d.execute(
                text("INSERT INTO context_compactions (id, session_id, summary, first_kept_id, tokens_before, created_at, usage_json, details_json) "
                     "VALUES (:id, :session_id, :summary, :first_kept_id, :tokens_before, :created_at, :usage_json, :details_json)"),
                {"id": entry.id, "session_id": entry.session_id, "summary": entry.summary,
                 "first_kept_id": entry.first_kept_id, "tokens_before": entry.tokens_before,
                 "created_at": entry.created_at, "usage_json": json.dumps(entry.usage or {}, ensure_ascii=False),
                 "details_json": json.dumps(entry.details or {}, ensure_ascii=False)},
            )
            d.commit()
        finally:
            d.close()
    except Exception as exc:
        logger.warning("compaction save failed (non-blocking): %s", exc)


def load_latest_entry(db, session_id: str) -> CompactionEntry | None:
    row = db.execute(
        text("SELECT * FROM context_compactions WHERE session_id=:sid ORDER BY created_at DESC LIMIT 1"),
        {"sid": session_id},
    ).fetchone()
    if not row:
        return None
    # SQLAlchemy 2.0 的 Row 不支持 row["col"] 字符串索引（抛 "tuple indices must be
    # integers or slices, not str"），必须走 _mapping —— 之前这里让第二次起的压缩全部
    # 静默失败（D-070 根因）。
    m = row._mapping
    return CompactionEntry(
        id=m["id"], session_id=m["session_id"], summary=m["summary"],
        first_kept_id=m["first_kept_id"], tokens_before=m["tokens_before"], created_at=m["created_at"],
        usage=json.loads(m["usage_json"] or "{}"), details=json.loads(m["details_json"] or "{}"),
    )


# ---------------- 公共入口（companion.py + 三场景引擎共用）----------------

def maybe_compact(db, user_id: str, session_id: str | None, turns: list[dict], client) -> tuple[list[dict], str | None]:
    """长对话压缩的统一入口（D-070 接四引擎；D-083 修 token 上升根因）。

    - 开关关闭 → 原样返回 turns（逐字节回退，零影响）
    - 触发判定只看【高水位边界后的新消息】：旧摘要只读注入，不进判定、不进 summarizer
    - 压缩成功 → 边界推进到 new_rows 的最大真实 ChatMessage.id（不再内容相等匹配）
    - 新摘要 = 旧摘要 + 增量段（确定性合并 + 有界），不滚雪球
    - 任何失败 → 原样返回 turns（压缩是增强，不是主链路依赖）
    调用方把摘要作为 system 消息插在历史前（PI: system + summary + kept messages），一处注入。
    """
    if not compaction_enabled():
        return turns, None

    sid = session_id or ("default:" + user_id)

    # 关键（D-070）：摘要一旦落库就每轮持续注入——早期事实靠它保住。
    # D-083：摘要只读——只作为 system 前缀返回给调用方；旧实现把它塞进 compress_input，
    # 中文 1 字≈1 token 使摘要单独越触发线 → 每轮触发的正反馈，现已切断。
    summary = None
    try:
        prev = load_latest_entry(db, sid)
        if prev:
            summary = prev.summary

        from memory.models import ChatMessage
        from sqlalchemy import select

        all_rows = db.scalars(
            select(ChatMessage)
            .where(ChatMessage.user_id == user_id,
                   ChatMessage.session_id == (session_id or ""))
            .order_by(ChatMessage.id.asc())
        ).all()

        # D-083：真实 ChatMessage.id 高水位边界。旧实现拿"第一条保留消息的文本"去全量
        # new_rows 做 content 相等匹配（旧 cc.py:388-392/406-409），重复话术会命中更早一条，
        # 匹配不上就回退 0 → 下一轮 isdigit("0") 真 → 全量重压。现在直接读高水位，
        # 并校验该 id 确实属于当前会话，杜绝 D-077 遗留的 index 行被当真实 id。
        boundary_id = None
        if prev and prev.first_kept_id and prev.first_kept_id.isdigit():
            candidate = int(prev.first_kept_id)
            if candidate > 0 and any(r.id == candidate for r in all_rows):
                boundary_id = candidate
            else:
                logger.warning("stale compaction boundary %s not in session %s; reset to full history",
                               prev.first_kept_id, sid)

        new_rows = [r for r in all_rows if boundary_id is None or r.id > boundary_id]
        # 触发判定不含摘要（D-083 核心）：只用边界后的新消息算 token。
        decision = [{"role": r.role, "content": r.content} for r in new_rows]
        need_compact = should_compact(estimate_context_tokens(decision))

        if need_compact:
            kept, incremental, engine_used = None, None, None

            # D-080：优先走 LangChain SummarizationMiddleware；传入的消息不含旧摘要 system，
            # 且用同口径 token_counter，中间件内部 before_model 判定与我们的判定一致（两处都不含摘要）。
            lc_on = os.getenv("USE_LANGCHAIN_COMPACTION", "1").strip().lower() in {"1", "true", "yes", "on"}
            if lc_on:
                try:
                    from memory import langchain_compact as lc
                    from config import get_settings as _gs

                    def _lc_token_counter(msgs):
                        return sum(estimate_tokens({"content": getattr(m, "content", "") or ""}) for m in msgs)

                    lc_result = lc.compact_via_langchain(
                        decision, client,
                        trigger_tokens=DEFAULT_CONTEXT_WINDOW - DEFAULT_RESERVE_TOKENS,
                        keep_messages=_gs().session_context_max_turns,
                        token_counter=_lc_token_counter,
                    )
                    if lc_result:
                        for t in lc_result:
                            if t.get("role") == "system" and lc.SUMMARY_BLOCK_MARK in t.get("content", ""):
                                incremental = t["content"].split(lc.SUMMARY_BLOCK_MARK + "\n", 1)[-1]
                                break
                        if incremental:
                            # D-083 去双注入：摘要只由调用方（companion/breakup/...）注入一次；
                            # kept 里不能再带一条 SUMMARY_BLOCK_MARK system。
                            kept = [t for t in lc_result
                                    if not (t.get("role") == "system" and lc.SUMMARY_BLOCK_MARK in t.get("content", ""))]
                            engine_used = "langchain"
                except Exception as exc:
                    logger.warning("langchain compaction path failed, fallback to legacy: %s", exc)

            # 自研回退（D-070/D-072 已验证）；也用于 USE_LANGCHAIN_COMPACTION=0。
            # D-083：不传 previous_entry —— summarizer 只看新消息，旧摘要由 merge_summary 确定性拼接。
            if kept is None:
                result = compact(decision, client, sid)
                if result.error or result.entry is None:
                    logger.warning("compaction skipped: %s", result.error)
                else:
                    incremental = result.entry.summary
                    kept = result.kept_messages
                    engine_used = "legacy"

            if kept is not None and incremental:
                combined = merge_summary(prev.summary if prev else None, incremental)
                # D-083 高水位：本轮喂给压缩器的最后一条真实消息 id；不再 content 相等匹配。
                new_boundary = max(r.id for r in new_rows)
                before_tokens = estimate_context_tokens(decision)
                after_tokens = estimate_context_tokens(kept)
                entry = CompactionEntry(
                    id=uuid.uuid4().hex, session_id=sid, summary=combined,
                    first_kept_id=str(int(new_boundary)), tokens_before=before_tokens,
                    created_at=datetime.now(timezone.utc).isoformat(),
                    details={"engine": engine_used, "before_tokens": before_tokens,
                             "after_tokens": after_tokens, "boundary_before": boundary_id or 0,
                             "boundary_after": new_boundary, "summary_len": len(combined),
                             "n_new_rows": len(new_rows)},
                )
                save_entry(db, entry)
                summary = combined
                return kept, summary
    except Exception as exc:
        logger.warning("compaction failed, keep original turns: %s", exc)
    # 没触发压缩 / 压缩失败：turns 原样，但已落库的摘要继续带着
    return turns, summary
