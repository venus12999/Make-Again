"""D-089 改动1 · 事实即时固化快速通道（默认生效）离线单测。

验收四条：
  V1 纯函数筛选：只收显式高置信 user/object，去重/截断；默认生效。
  （测试基线用显式 USE_FACT_FASTPATH=0 构造关臂对照，产品运行恒为开臂。）
  V2 关闭逐字节：关臂零写库、get 恒 []、_context_block 输出与开臂"无快速事实"逐字节相等。
  V3 开启立即可见：写入→读取→注入上下文；累积去重；跨 Journey 隔离。
  V4 失败回退：落库/读取异常 swallow；_do_write 快速通道失败不破坏已完成的记忆落库；
     并证明 Confirm 确认流在开/关两臂都照常执行（不绕过用户控制权）。

口径：纯离线 mock，无网络、无真 key、无压缩链路；运行
  pytest -q tests/test_fact_fastpath.py
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from agent import companion
from memory import async_write, confirm as confirm_mod, facts, portrait, store
from memory.db import SessionLocal
from memory.models import Portrait, User
from memory.scope import current_db


@pytest.fixture(autouse=True)
def _flag_clean(monkeypatch):
    # 默认已生效；测试基线统一显式关，各用例再按需 setenv("1") 切开臂
    monkeypatch.setenv("USE_FACT_FASTPATH", "0")


@pytest.fixture
def db():
    s = SessionLocal()
    s.add(User(id="u-fastpath"))
    s.commit()
    yield s
    s.close()


_FACTS = [
    {"kind": "user", "fact": "我叫林夏", "confidence": 0.9},
    {"kind": "object", "fact": "猫叫橘子", "confidence": 0.8},
    {"kind": "goal", "fact": "我想重新开始", "confidence": 0.99},
    {"kind": "user", "fact": "低置信", "confidence": 0.5},
    {"kind": "user", "fact": "没写置信"},
    {"kind": "user", "fact": "我叫林夏", "confidence": 0.95},  # 重复
]


# ==================== V1：纯函数筛选 ====================
def test_v1_select_fast_facts_and_default_on(monkeypatch):
    monkeypatch.delenv("USE_FACT_FASTPATH", raising=False)
    assert facts.fastpath_enabled() is True, "默认必须生效（产品核心机制，用户无需配置）"
    assert facts.select_fast_facts(_FACTS) == ["我叫林夏", "猫叫橘子"]
    assert facts.select_fast_facts(_FACTS, max_n=1) == ["我叫林夏"]
    assert facts.select_fast_facts([]) == []
    # 其它 kind / 低置信 / 缺 confidence 都被排除
    assert "我想重新开始" not in facts.select_fast_facts(_FACTS)
    assert "没写置信" not in facts.select_fast_facts(_FACTS)


# ==================== V2：关闭逐字节回退 ====================
def test_v2_off_is_byte_for_byte_baseline(db, monkeypatch):
    monkeypatch.setenv("USE_FACT_FASTPATH", "0")
    assert facts.fastpath_enabled() is False
    assert portrait.upsert_fast_facts(db, "u-fastpath", _FACTS) == []
    assert portrait.get_fast_facts(db, "u-fastpath") == []
    rows = db.execute(
        select(Portrait).where(Portrait.user_id == "u-fastpath", Portrait.kind == "fast_facts")
    ).scalars().all()
    assert rows == [], "关臂不得写任何快速事实画像"

    # 同一份数据：关臂输出 vs 开臂但无快速事实 → 逐字节相等（注入段完全不出现）
    off_block = companion._context_block(db, "u-fastpath", "我叫什么？", {}, [], None)
    monkeypatch.setenv("USE_FACT_FASTPATH", "1")
    on_empty_block = companion._context_block(db, "u-fastpath", "我叫什么？", {}, [], None)
    assert off_block.encode("utf-8") == on_empty_block.encode("utf-8")
    assert "[刚记住的关键事实]" not in off_block


# ==================== V3：开启立即可见 + 累积去重 + Journey 隔离 ====================
def test_v3_on_visible_and_accumulate(db, monkeypatch):
    monkeypatch.setenv("USE_FACT_FASTPATH", "1")
    assert facts.fastpath_enabled() is True

    assert portrait.upsert_fast_facts(
        db, "u-fastpath", [{"kind": "user", "fact": "我叫林夏", "confidence": 0.9}]
    ) == ["我叫林夏"]
    assert portrait.get_fast_facts(db, "u-fastpath") == ["我叫林夏"]

    block = companion._context_block(db, "u-fastpath", "我叫什么？", {}, [], None)
    assert "[刚记住的关键事实]" in block
    assert "- 我叫林夏" in block

    # 第二轮追加：去重 + 保序
    portrait.upsert_fast_facts(db, "u-fastpath", [
        {"kind": "user", "fact": "我叫林夏", "confidence": 0.95},
        {"kind": "object", "fact": "猫叫橘子", "confidence": 0.85},
    ])
    assert portrait.get_fast_facts(db, "u-fastpath") == ["我叫林夏", "猫叫橘子"]

    # 上限截断（cap=2）
    portrait.upsert_fast_facts(db, "u-fastpath", [
        {"kind": "user", "fact": "从事设计师", "confidence": 0.9},
    ], max_n=2)
    assert portrait.get_fast_facts(db, "u-fastpath") == ["猫叫橘子", "从事设计师"]


def test_v3_companion_isolation(db, monkeypatch):
    monkeypatch.setenv("USE_FACT_FASTPATH", "1")
    db.info["companion_id"] = "journey-A"
    portrait.upsert_fast_facts(db, "u-fastpath", [
        {"kind": "user", "fact": "A旅程的名字林夏", "confidence": 0.9}])
    assert portrait.get_fast_facts(db, "u-fastpath") == ["A旅程的名字林夏"]
    db.info["companion_id"] = "journey-B"
    assert portrait.get_fast_facts(db, "u-fastpath") == [], "新 Journey 读不到旧 Journey 快速事实"


# ==================== V4：失败回退 + 确认流不被绕过 ====================
def test_v4_read_write_failure_fallback(db, monkeypatch):
    monkeypatch.setenv("USE_FACT_FASTPATH", "1")

    def boom(*a, **kw):
        raise RuntimeError("simulated db failure")

    monkeypatch.setattr(store, "upsert_portrait", boom)
    assert portrait.upsert_fast_facts(
        db, "u-fastpath", [{"kind": "user", "fact": "X", "confidence": 0.9}]) == []
    monkeypatch.setattr(store, "get_portrait", boom)
    assert portrait.get_fast_facts(db, "u-fastpath") == []


class _FakeClient:
    mock = True
    settings = type("S", (), {"llm_fast_model": "fake"})()


def _setup_do_write(monkeypatch, calls: dict):
    """把 _do_write 的外部依赖全部替换为离线桩，只保留真实落库路径。"""
    monkeypatch.setattr(async_write, "LLMClient", _FakeClient)

    def fake_extract(client, message):
        return {
            "summary": message[:20], "importance": 5.0, "emotion": None,
            "place_tag": None, "time_tag": None,
            "facts": [{"kind": "user", "fact": "我叫林夏", "confidence": 0.9}],
        }

    monkeypatch.setattr("memory.extract.extract_turn", fake_extract)

    def fake_submit(db, user_id, **kw):
        calls["submit_candidate"] += 1
        calls["facts_passed"] = list(kw.get("facts") or [])
        return {"mode": "confirm", "candidate_id": "cand-1"}

    monkeypatch.setattr(confirm_mod, "submit_candidate", fake_submit)
    monkeypatch.setattr("memory.jobs.enqueue", lambda *a, **kw: None)
    monkeypatch.setattr("memory.jobs.flush_intents", lambda *a, **kw: None)
    monkeypatch.setattr("agent.echo.maybe_capture_echo", lambda *a, **kw: None)


@pytest.mark.parametrize("flag,expected_rows", [("0", 0), ("1", 1)])
def test_v4_do_write_wiring_and_confirm_flow(db, monkeypatch, flag, expected_rows):
    monkeypatch.setenv("USE_FACT_FASTPATH", flag)
    calls = {"submit_candidate": 0, "facts_passed": []}
    _setup_do_write(monkeypatch, calls)
    db.info["borrowed"] = True  # _do_write 的 db.close() 变 no-op，便于断言后读库
    token = current_db.set(db)
    try:
        async_write._do_write("u-fastpath", "我叫林夏", "chat")
    finally:
        current_db.reset(token)

    # 确认流两臂都跑，用户控制权未被绕过
    assert calls["submit_candidate"] == 1
    assert calls["facts_passed"] and calls["facts_passed"][0]["fact"] == "我叫林夏"
    rows = db.execute(
        select(Portrait).where(Portrait.user_id == "u-fastpath", Portrait.kind == "fast_facts")
    ).scalars().all()
    assert len(rows) == expected_rows
    if expected_rows:
        assert rows[0].content["items"] == ["我叫林夏"]
    else:
        assert portrait.get_fast_facts(db, "u-fastpath") == []


def test_v4_do_write_fastpath_failure_does_not_break(db, monkeypatch):
    monkeypatch.setenv("USE_FACT_FASTPATH", "1")
    calls = {"submit_candidate": 0, "facts_passed": []}
    _setup_do_write(monkeypatch, calls)

    def boom(*a, **kw):
        raise RuntimeError("fastpath down")

    monkeypatch.setattr(portrait, "upsert_fast_facts", boom)
    db.info["borrowed"] = True
    token = current_db.set(db)
    try:
        async_write._do_write("u-fastpath", "我叫林夏", "chat")  # 不抛
    finally:
        current_db.reset(token)
    assert calls["submit_candidate"] == 1, "快速通道失败不能影响 Candidate 确认流"
