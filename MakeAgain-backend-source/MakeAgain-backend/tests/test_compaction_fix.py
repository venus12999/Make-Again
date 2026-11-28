"""D-083 压缩 token 上升根因修复的离线确定性单测（无 key、无真模型、无 8000）。

按 docs/COMPACTION_TOKEN_ROOTCAUSE_PLAN.md §4.1 的 T1~T6 写死判据：
- T1 真实 ChatMessage.id 高水位边界（含"重复话术"内容相等匹配的回归陷阱）
- T2 旧摘要不参与触发判定
- T3 无新增消息时不重复压缩（只压一次）
- T4 摘要有界 + 不滚雪球（早期事实仍在）
- T5 LangChain 臂去掉双注入
- T6 关臂逐字节回退

口径：fake db + fake client + 真 CompactionEntry schema；合成中文语料，非真人金标。
"""
from __future__ import annotations

import types

import pytest

from memory import context_compaction as cc
from memory import langchain_compact as lc


class _Row:
    def __init__(self, row_id: int, role: str, content: str):
        self.id = row_id
        self.role = role
        self.content = content


class _FakeDB:
    """只实现 maybe_compact 用到的 db.scalars(...).all()。"""

    def __init__(self, rows: list[_Row]):
        self.rows = rows

    def scalars(self, _stmt):
        return types.SimpleNamespace(all=lambda: list(self.rows))


class _FakeSettings:
    llm_fast_model = "hy4-flash-free"
    session_context_max_turns = 6


class _FakeClient:
    def __init__(self, summary: str = "增量段：林夏仍在，用户情绪趋稳，接续要点保留。"):
        self.settings = _FakeSettings()
        self.summary = summary
        self.calls = 0

    def chat(self, _messages, **_kw):
        self.calls += 1
        return {"content": self.summary, "usage": {"prompt_tokens": 10, "completion_tokens": 2}}


def _entry(summary: str, first_kept_id: str) -> cc.CompactionEntry:
    return cc.CompactionEntry(
        id="prev-entry", session_id="s1", summary=summary, first_kept_id=first_kept_id,
        tokens_before=0, created_at="2026-01-01T00:00:00+00:00",
    )


@pytest.fixture(autouse=True)
def _fast_threshold(monkeypatch):
    """把触发线压到 300 token，中文 350 字消息单条即越线（快速确定性）。"""
    monkeypatch.setattr(cc, "DEFAULT_CONTEXT_WINDOW", 400)
    monkeypatch.setattr(cc, "DEFAULT_RESERVE_TOKENS", 100)
    # should_compact 的默认参数在定义时绑定，patch 模块常量不会影响它 → 直接 patch 判定函数
    monkeypatch.setattr(cc, "should_compact", lambda tokens, **_kw: tokens > 300)
    monkeypatch.setenv("USE_CONTEXT_COMPACTION", "1")
    monkeypatch.setenv("USE_LANGCHAIN_COMPACTION", "0")  # 默认走 legacy，T5 单独开
    monkeypatch.setattr(cc, "COMPACTION_SUMMARY_MAX_CHARS", 2000)


def _patch_legacy(monkeypatch, saved: list, incremental: str = "增量段：林夏仍在，用户情绪趋稳。"):
    """把 compact() 替成可控 fake：摘要固定、kept=末尾两条；save_entry 只记录不落库。"""

    def fake_compact(msgs, client, sid, **_kw):
        return cc.CompactionResult(
            entry=cc.CompactionEntry(id="new", session_id=sid, summary=incremental,
                                     first_kept_id="999", tokens_before=0, created_at=""),
            kept_messages=msgs[-2:],
        )

    monkeypatch.setattr(cc, "compact", fake_compact)
    monkeypatch.setattr(cc, "save_entry", lambda _db, entry: saved.append(entry))


def _same_content_rows(n: int, content: str) -> list[_Row]:
    """n 条内容完全相同的行——专门复现旧实现 content 相等匹配命中更早 id 的 bug。"""
    return [_Row(i, "user" if i % 2 else "assistant", content) for i in range(1, n + 1)]


# ---------------------------------------------------------------- T1 / T3

def test_t1_real_id_high_water_boundary_and_no_content_match(monkeypatch):
    content = "这件事我反复想了很多遍还是难受" * 30  # 中文 >300 token，单条即越线
    rows = _same_content_rows(10, content)  # 全部内容相同 → 内容匹配必然命中更早 id
    saved: list[cc.CompactionEntry] = []
    _patch_legacy(monkeypatch, saved)
    monkeypatch.setattr(cc, "load_latest_entry", lambda _db, _sid: _entry("旧摘要林夏", "4"))

    turns, summary = cc.maybe_compact(_FakeDB(rows), "u1", "s1", [], _FakeClient())

    assert len(saved) == 1
    # 边界 = new_rows(5..10) 的真实最大 id = 10；旧实现内容匹配会得到 5 或回退 0。
    assert saved[0].first_kept_id == "10"
    assert saved[0].details["boundary_before"] == 4
    assert saved[0].details["boundary_after"] == 10
    assert summary is not None and "林夏" in summary
    assert turns and all(t["content"] == content for t in turns)

    # T3：无新增消息 → decision 为空 → 不再触发压缩（行数不变、turns 原样）
    monkeypatch.setattr(cc, "load_latest_entry", lambda _db, _sid: saved[0])
    before = len(saved)
    turns2 = []
    t2, s2 = cc.maybe_compact(_FakeDB(rows), "u1", "s1", turns2, _FakeClient())
    assert len(saved) == before
    assert t2 == turns2 and s2 == summary

    # 再进一条消息 → 边界严格递增到 11（建立在 T1 的新边界之上）
    rows3 = rows + [_Row(11, "user", content)]
    monkeypatch.setattr(cc, "load_latest_entry", lambda _db, _sid: saved[0])
    t3, s3 = cc.maybe_compact(_FakeDB(rows3), "u1", "s1", [], _FakeClient())
    assert len(saved) == before + 1
    assert int(saved[-1].first_kept_id) > int(saved[0].first_kept_id)
    assert saved[-1].first_kept_id == "11"


def test_t1_stale_index_boundary_reset(monkeypatch):
    """D-077 残留的 index 型边界（不在本会话真实 id 里）必须被丢弃，不能当边界用。"""
    content = "难受的事情反复想了很多遍还是没有答案" * 30
    rows = _same_content_rows(8, content)
    saved: list[cc.CompactionEntry] = []
    _patch_legacy(monkeypatch, saved)
    # 用一个绝不可能存在的 id 模拟 D-077 遗留的 index 行（旧实现会 isdigit 后当真边界）
    monkeypatch.setattr(cc, "load_latest_entry", lambda _db, _sid: _entry("旧摘要", "9999"))
    cc.maybe_compact(_FakeDB(rows), "u1", "s1", [], _FakeClient())
    assert len(saved) == 1
    assert saved[0].details["boundary_before"] == 0
    assert saved[0].first_kept_id == "8"


# ---------------------------------------------------------------- T2

def test_t2_long_summary_does_not_trigger(monkeypatch):
    rows = [_Row(1, "user", "还好"), _Row(2, "assistant", "我在")]
    saved: list[cc.CompactionEntry] = []
    _patch_legacy(monkeypatch, saved)
    long_summary = "旧摘要" * 1700  # ~5100 字，旧实现单条就 5000+ token
    monkeypatch.setattr(cc, "load_latest_entry", lambda _db, _sid: _entry(long_summary, "0"))

    turns = [{"role": "user", "content": "还好"}, {"role": "assistant", "content": "我在"}]
    out_turns, out_summary = cc.maybe_compact(_FakeDB(rows), "u1", "s1", turns, _FakeClient())

    assert saved == [], "只有 2 条短新消息不应触发压缩"
    assert out_turns == turns and out_summary == long_summary


# ---------------------------------------------------------------- T4

def test_t4_summary_bounded_no_snowball_and_facts_kept(monkeypatch):
    monkeypatch.setattr(cc, "COMPACTION_SUMMARY_MAX_CHARS", 200)
    content = "我们聊了很多关于那段关系的事" * 30
    rows = _same_content_rows(10, content)
    saved: list[cc.CompactionEntry] = []
    _patch_legacy(monkeypatch, saved, incremental="增量段：周明远还在，橘子也在。")
    old = ("## 这段关系/话题\n- 分手疗愈\n\n## 用户的画像与偏好\n- 喜欢半勺糖豆浆\n\n"
           "## 已聊过的重要事实\n- 林夏、周明远、橘子都在\n\n"
           "## 陪伴者做过什么\n- " + "陪伴者说过的很长很长的废话" * 80)
    assert len(old) > 200
    monkeypatch.setattr(cc, "load_latest_entry", lambda _db, _sid: _entry(old, "4"))

    cc.maybe_compact(_FakeDB(rows), "u1", "s1", [], _FakeClient())

    assert len(saved) == 1
    merged = saved[0].summary
    assert len(merged) <= 200, f"摘要未受上界约束: {len(merged)}"
    # 早期事实（旧摘要原文）与新事实都在 → D-070 语义没退化
    for fact in ("林夏", "周明远", "橘子"):
        assert fact in merged, f"有界截断丢了事实 {fact}: {merged}"
    # 不是"旧摘要原文 + 增量"的单调全量拼接
    assert len(merged) < len(old) + len("增量段：周明远还在，橘子也在。")


def test_t4_bound_summary_keeps_priority_sections():
    summary = ("## 陪伴者做过什么\n- " + "x" * 300 + "\n\n"
               "## 已聊过的重要事实\n- 林夏于分手当天说过不合适")
    out = cc.bound_summary(summary, 120)
    assert out and len(out) <= 120
    assert "林夏" in out
    assert out != summary


# ---------------------------------------------------------------- T5

def test_t5_langchain_arm_has_no_double_injection(monkeypatch):
    monkeypatch.setenv("USE_LANGCHAIN_COMPACTION", "1")
    content = "这段对话我们聊了很多轮还是很难受" * 30
    rows = _same_content_rows(10, content)
    saved: list[cc.CompactionEntry] = []
    monkeypatch.setattr(cc, "save_entry", lambda _db, entry: saved.append(entry))
    monkeypatch.setattr(cc, "load_latest_entry", lambda _db, _sid: _entry("旧摘要林夏", "4"))

    def fake_lc(turns, client, *, trigger_tokens, keep_messages, token_counter=None, summarizer_fn=None):
        assert all("system" != t.get("role") for t in turns), "传给中间件的消息不能含旧摘要"
        assert token_counter is not None, "必须注入同口径 token_counter"
        return [
            {"role": "system", "content": lc.SUMMARY_BLOCK_MARK + "\n增量段林夏"},
            {"role": "user", "content": "新消息1"},
            {"role": "assistant", "content": "新消息2"},
        ]

    monkeypatch.setattr(lc, "compact_via_langchain", fake_lc)
    kept, summary = cc.maybe_compact(_FakeDB(rows), "u1", "s1", [], _FakeClient())

    assert not any(t.get("role") == "system" and lc.SUMMARY_BLOCK_MARK in t.get("content", "") for t in kept), \
        "kept 里不能再带摘要 system（调用方已注入一次）"
    assert [t["content"] for t in kept] == ["新消息1", "新消息2"]
    assert summary and "林夏" in summary
    assert saved and saved[0].details["engine"] == "langchain"
    assert saved[0].first_kept_id == "10"


# ---------------------------------------------------------------- T6

def test_t6_off_switch_byte_identical(monkeypatch):
    monkeypatch.setenv("USE_CONTEXT_COMPACTION", "0")
    content = "这件事我反复想了很多遍还是难受" * 30
    rows = _same_content_rows(10, content)
    saved: list[cc.CompactionEntry] = []
    _patch_legacy(monkeypatch, saved)
    client = _FakeClient()
    turns = [{"role": "user", "content": "原样"}, {"role": "assistant", "content": "回退"}]

    out_turns, out_summary = cc.maybe_compact(_FakeDB(rows), "u1", "s1", turns, client)

    assert out_turns is turns
    assert out_summary is None
    assert saved == [] and client.calls == 0
