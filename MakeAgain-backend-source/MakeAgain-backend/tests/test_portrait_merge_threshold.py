"""任务C 画像合并双阈值：离线真实 SQLite 单测（零网络、零 key、零 uvicorn）。

验收点（全部真跑，不 mock 判定本身）：
1. 未达任何阈值 → 不合并、零 LLM 调用；
2. token 达 portrait_merge_token_budget → 合并（条数远低于旧 portrait_merge_every）；
3. 空闲达 portrait_merge_idle_hours → 合并（条数与 token 都未达标）；
4. 阈值估算抛异常 → 回退旧固定条数判定（不崩链路）；
5. PORTRAIT_MERGE_DUAL_THRESHOLD=0 → 逐字节回退旧条数语义（含"token 达标也不合并"）；
6. LLM 调用上限 portrait_merge_llm_max_calls → 0 次/1 次真实生效；
7. USE_ENTITY_PORTRAIT=1 的证据画像路径同样吃双阈值。

运行：pytest -q tests/test_portrait_merge_threshold.py
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from config import get_settings
from memory import entity_graph, portrait, store
from memory.db import SessionLocal, init_db
from memory.models import Portrait


@pytest.fixture(autouse=True)
def _threshold_isolation(monkeypatch):
    monkeypatch.delenv("PORTRAIT_MERGE_DUAL_THRESHOLD", raising=False)
    monkeypatch.setenv("USE_ENTITY_PORTRAIT", "0")
    monkeypatch.setenv("ENTITY_GRAPH_DB_PATH", ":memory:")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def db():
    init_db()
    with SessionLocal() as session:
        yield session


class FakeClient:
    """不联网的 LLM 替身：只记录调用次数与 prompt，返回可脚本化的 dict/空值。"""

    mock = False

    class settings:
        llm_fast_model = "fake-fast-model"

    def __init__(self, replies=None):
        self.replies = list(replies) if replies is not None else [{"likes": "猫", "owns_dog": "养狗"}]
        self.calls = 0
        self.prompts: list[str] = []

    def chat_json(self, messages, **kwargs):
        self.calls += 1
        self.prompts.append(messages[-1]["content"])
        reply = self.replies[min(self.calls - 1, len(self.replies) - 1)]
        return reply, {}


def _seed(db, user_id: str, *, n: int = 3, content: str = "我喜欢猫",
          fact: str = "喜欢猫", watermark_age_hours: float = 0.0,
          memory_offset_hours: float = 0.01) -> datetime:
    """建 user 画像水位线 + n 条后续记忆；可选把水位线推到过去以造"空闲"。"""
    store.upsert_portrait(db, user_id, "user", {"likes": "暂未提及"}, status="draft")
    row = db.execute(
        select(Portrait).where(Portrait.user_id == user_id, Portrait.kind == "user")
    ).scalar_one()
    watermark = row.updated_at
    if watermark_age_hours:
        row.updated_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=watermark_age_hours)
        db.commit()
        db.refresh(row)
        watermark = row.updated_at
    for i in range(n):
        m = store.add_memory(
            db, user_id, content=f"{content}-{i}",
            facts=[{"kind": "user", "fact": fact, "confidence": 0.9, "linked_memory_ids": []}],
        )
        m.ts = watermark + timedelta(hours=memory_offset_hours * (i + 1))
    db.commit()
    return watermark


def _due(db, user_id: str):
    return portrait._merge_due(db, user_id, portrait._user_updated_at(db, user_id))


# ---------- 1. 未达阈值 ----------
def test_below_all_thresholds_no_merge(db):
    _seed(db, "pt-below", n=3)
    client = FakeClient()
    due, detail = _due(db, "pt-below")
    print("\n[below] detail:", detail)
    assert due is False
    assert detail["reason"] == "below_all"
    assert detail["tokens"] < get_settings().portrait_merge_token_budget
    assert detail["idle_seconds"] < get_settings().portrait_merge_idle_hours * 3600
    before = store.get_portrait(db, "pt-below", "user")
    assert portrait.merge_if_due(db, "pt-below", client) is False
    assert client.calls == 0
    assert store.get_portrait(db, "pt-below", "user") == before


# ---------- 2. token 阈值 ----------
def test_token_threshold_merges_before_count_limit(db):
    # 1100 个中文字符 ≈ 1100 token（复用 context_compaction 的中文口径），
    # 但只有 3 条记忆，远低于旧 portrait_merge_every=20。
    _seed(db, "pt-token", n=3, content="猫" * 1100)
    client = FakeClient()
    due, detail = _due(db, "pt-token")
    print("\n[token] detail:", detail)
    assert due is True
    assert detail["reason"] == "token"
    assert detail["tokens"] >= get_settings().portrait_merge_token_budget
    assert detail["recent"] < get_settings().portrait_merge_every
    assert portrait.merge_if_due(db, "pt-token", client) is True
    assert client.calls == 1
    assert store.get_portrait(db, "pt-token", "user").get("likes") == "猫"


# ---------- 3. idle 阈值 ----------
def test_idle_threshold_merges_with_few_short_memories(db):
    _seed(db, "pt-idle", n=3, watermark_age_hours=2.0, memory_offset_hours=0.1)
    client = FakeClient()
    due, detail = _due(db, "pt-idle")
    print("\n[idle] detail:", detail)
    assert due is True
    assert detail["reason"] == "idle"
    assert detail["idle_seconds"] >= 3600
    assert detail["tokens"] < get_settings().portrait_merge_token_budget
    assert detail["recent"] < get_settings().portrait_merge_every
    assert portrait.merge_if_due(db, "pt-idle", client) is True
    assert client.calls == 1
    assert store.get_portrait(db, "pt-idle", "user").get("likes") == "猫"


# ---------- 4. 异常回退 ----------
def test_estimation_exception_falls_back_to_legacy_count(db, monkeypatch):
    def boom(recent):
        raise RuntimeError("token estimator boom (verification fixture)")

    monkeypatch.setattr(portrait, "_pending_tokens", boom)
    _seed(db, "pt-exc-few", n=3)
    due, detail = _due(db, "pt-exc-few")
    print("\n[exception/few] detail:", detail)
    assert due is False
    assert detail["reason"] == "exception_fallback_count"

    _seed(db, "pt-exc-many", n=get_settings().portrait_merge_every)
    due, detail = _due(db, "pt-exc-many")
    print("\n[exception/many] detail:", detail)
    assert due is True
    client = FakeClient()
    assert portrait.merge_if_due(db, "pt-exc-many", client) is True
    assert client.calls == 1


# ---------- 5. 关臂回退 ----------
def test_switch_off_keeps_legacy_count_semantics(db, monkeypatch):
    monkeypatch.setenv("PORTRAIT_MERGE_DUAL_THRESHOLD", "0")
    _seed(db, "pt-legacy", n=3, content="猫" * 1100)
    client = FakeClient()
    due, detail = _due(db, "pt-legacy")
    print("\n[switch-off] detail:", detail)
    assert due is False
    assert detail["reason"] == "legacy_count"
    assert portrait.merge_if_due(db, "pt-legacy", client) is False
    assert client.calls == 0  # token 达标也不触发：关臂只认旧条数

    _seed(db, "pt-legacy-20", n=get_settings().portrait_merge_every)
    due, detail = _due(db, "pt-legacy-20")
    assert due is True
    assert portrait.merge_if_due(db, "pt-legacy-20", FakeClient()) is True


# ---------- 6. LLM 成本上限 ----------
def test_llm_cap_zero_makes_no_call(db, monkeypatch):
    monkeypatch.setattr(get_settings(), "portrait_merge_llm_max_calls", 0)
    _seed(db, "pt-cap0", n=3, content="猫" * 1100)
    due, _ = _due(db, "pt-cap0")
    assert due is True  # 阈值确实达标
    client = FakeClient()
    assert portrait.merge_if_due(db, "pt-cap0", client) is False
    print("\n[cap0] llm calls:", client.calls)
    assert client.calls == 0


def test_llm_cap_one_stops_after_first_empty_reply(db, monkeypatch):
    monkeypatch.setattr(get_settings(), "portrait_merge_llm_max_calls", 1)
    _seed(db, "pt-cap1", n=3, content="猫" * 1100)
    client = FakeClient(replies=[None, {"likes": "猫"}])  # 第二次才有效，但上限=1 不允许
    assert portrait.merge_if_due(db, "pt-cap1", client) is False
    print("\n[cap1] llm calls:", client.calls)
    assert client.calls == 1
    assert store.get_portrait(db, "pt-cap1", "user").get("likes") == "暂未提及"


# ---------- 7. 证据画像路径同样吃双阈值 ----------
def test_entity_path_uses_dual_threshold(db, monkeypatch):
    monkeypatch.setenv("USE_ENTITY_PORTRAIT", "1")
    entity_graph.reset()
    _seed(db, "pt-entity", n=3, watermark_age_hours=2.0, memory_offset_hours=0.1)
    client = FakeClient()
    assert portrait.merge_if_due(db, "pt-entity", client) is True
    merged = store.get_portrait(db, "pt-entity", "user")
    print("\n[entity] likes:", merged.get("likes"), "| observations:", len(merged.get("observations") or []))
    assert merged.get("likes") == "猫"
    assert merged.get("observations")
    assert "HARD RULES" in client.prompts[-1]
    entity_graph.reset()
