"""D-089 改动2：事实逐字引用机械校验（USE_FACT_EVIDENCE）离线单测。

口径：不访问网络、不开 uvicorn、不依赖真模型。喂 1 条真 fact（evidence_quote
能在原文逐字找到）+ 1 条模型编造 fact（引用找不到）：
- 开关关：两条都留，且返回**同一个 facts 对象**（逐字节回退）；
- 开关开：只留真 fact，编造的被丢弃并记 warning；
- 校验异常：吞掉异常、保留全部 fact（失败不丢事实）；
- 从真 sqlite 的 chat_messages 读原文也能正确校验（不是只喂内存列表）。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from memory import extract as ext
from memory.db import SessionLocal

ORIGINAL = "我爸周明远上个月心梗走了，他是中学数学老师；我养的猫叫橘子，去年冬天走的。"

REAL_FACT = {
    "kind": "object",
    "fact": "父亲周明远因心梗去世",
    "confidence": 0.9,
    "evidence_quote": "我爸周明远上个月心梗走了",  # 逐字存在于 ORIGINAL
}
FAKE_FACT = {
    "kind": "user",
    "fact": "用户在谷歌总部上班",
    "confidence": 0.95,
    "evidence_quote": "我在谷歌总部上班",  # 编造：ORIGINAL 里找不到
}


@pytest.fixture
def facts():
    return [dict(REAL_FACT), dict(FAKE_FACT)]


def _switch_off(monkeypatch):
    # 默认已生效，关臂必须显式设假值（delenv 现在等于开臂）
    monkeypatch.setenv("USE_FACT_EVIDENCE", "0")


def _switch_on(monkeypatch):
    monkeypatch.setenv("USE_FACT_EVIDENCE", "1")


# --- ① 默认生效（产品核心机制，用户无需配置）/ 显式假值可关（仅故障隔离）---

def test_switch_default_on(monkeypatch):
    monkeypatch.delenv("USE_FACT_EVIDENCE", raising=False)
    assert ext.fact_evidence_enabled() is True, "默认必须生效"


def test_switch_values(monkeypatch):
    for value, expected in [("0", False), ("false", False), ("off", False), ("", False),
                            ("1", True), ("true", True), ("YES", True), ("on", True)]:
        monkeypatch.setenv("USE_FACT_EVIDENCE", value)
        assert ext.fact_evidence_enabled() is expected, value


# --- ② 关：两条都留 + 同一对象（逐字节回退） ---

def test_off_keeps_both_and_returns_same_object(facts, monkeypatch):
    _switch_off(monkeypatch)
    got = ext.filter_facts_by_evidence(None, "u1", facts, chat_texts=[ORIGINAL])
    assert got is facts
    assert len(got) == 2
    assert json.dumps(got, ensure_ascii=False, sort_keys=True) == json.dumps(
        facts, ensure_ascii=False, sort_keys=True
    )


# --- ③ 开：只留真的，编造的丢弃 + warning ---

def test_on_keeps_only_real_fact(facts, monkeypatch, caplog):
    _switch_on(monkeypatch)
    got = ext.filter_facts_by_evidence(None, "u1", facts, chat_texts=[ORIGINAL])
    assert len(got) == 1
    assert got[0]["evidence_quote"] == REAL_FACT["evidence_quote"]
    assert all("谷歌" not in f.get("fact", "") for f in got)
    assert "dropped 1/2 facts" in caplog.text


def test_on_keeps_fact_without_quote(monkeypatch):
    """D-090 默认开后修正：无引用可校验的 fact 保守保留，避免误杀提炼型事实。"""
    _switch_on(monkeypatch)
    no_quote = {"kind": "user", "fact": "用户喜欢喝豆浆"}
    got = ext.filter_facts_by_evidence(None, "u1", [no_quote], chat_texts=[ORIGINAL])
    assert got == [no_quote]  # 无引用且推导不出 → 无从校验 → 保守保留


def test_on_empty_quote_keep_then_fake_quote_dropped(monkeypatch):
    """空引用=无从校验保守保留；显式假引用但原文找不到=编造，丢弃。"""
    _switch_on(monkeypatch)
    empty = {"kind": "user", "fact": "用户喜欢喝豆浆", "evidence_quote": "   "}
    assert ext.filter_facts_by_evidence(None, "u1", [empty], chat_texts=[ORIGINAL]) == [empty]
    fake = {"kind": "user", "fact": "用户住在上海", "evidence_quote": "我住在上海"}
    assert ext.filter_facts_by_evidence(None, "u1", [fake], chat_texts=[ORIGINAL]) == []


# --- ④ 从真 chat_messages 读原文（in-process sqlite，非内存假列表） ---

def test_on_reads_chat_messages_from_db(facts, monkeypatch):
    _switch_on(monkeypatch)
    with SessionLocal() as db:
        db.execute(text(
            "INSERT INTO chat_messages (user_id, session_id, role, content, ts) "
            "VALUES (:u, :s, 'user', :c, '2026-11-29 10:00:00')"
        ), {"u": "u-evidence", "s": "s1", "c": ORIGINAL})
        db.commit()
        # 别的用户的原文不能当证据（隔离）
        db.execute(text(
            "INSERT INTO chat_messages (user_id, session_id, role, content, ts) "
            "VALUES (:u, :s, 'user', :c, '2026-11-29 10:00:01')"
        ), {"u": "u-other", "s": "s1", "c": FAKE_FACT["evidence_quote"]})
        db.commit()
        got = ext.filter_facts_by_evidence(db, "u-evidence", facts)
        assert len(got) == 1 and got[0]["fact"] == REAL_FACT["fact"]
        # 指定 session 过滤：错误 session 没有原文 → 无从校验 → 保守保留（不误杀）
        none = ext.filter_facts_by_evidence(db, "u-evidence", facts, session_id="missing")
        assert len(none) == 2
        # 但传当轮原文 fallback 后，仍然能严格拦住编造引用（后台 job 早于聊天落库的竞态）
        guarded = ext.filter_facts_by_evidence(
            db, "u-evidence", facts, session_id="missing", fallback_text=ORIGINAL
        )
        assert len(guarded) == 1 and guarded[0]["fact"] == REAL_FACT["fact"]


# --- ⑤ 校验异常回退：不丢 fact ---

def test_validation_exception_keeps_all_facts(facts, monkeypatch, caplog):
    _switch_on(monkeypatch)

    class BrokenDB:
        def execute(self, *a, **kw):
            raise RuntimeError("sqlite boom")

    got = ext.filter_facts_by_evidence(BrokenDB(), "u1", facts)
    assert got is facts
    assert len(got) == 2
    assert "keeping all facts" in caplog.text


def test_no_db_no_texts_keeps_all_facts(facts, monkeypatch):
    _switch_on(monkeypatch)
    got = ext.filter_facts_by_evidence(None, "u1", facts)  # 缺 db 且缺 chat_texts
    assert got is facts and len(got) == 2


# --- ⑥ 抽取侧：开关开才附 evidence_quote 并就地过滤；关时零副作用 ---

class FakeClient:
    settings = SimpleNamespace(llm_fast_model="fast-model")
    mock = False

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def chat_json(self, messages, temperature=0.2, model=None):
        self.calls.append(messages)
        return self.responses.pop(0), {}


def test_extract_attaches_evidence_and_filters_when_on(monkeypatch, caplog):
    _switch_on(monkeypatch)
    payload = {
        "facts": [dict(REAL_FACT), dict(FAKE_FACT)],
        "summary": "回忆父亲和猫", "importance": 8.0,
        "place_tag": None, "time_tag": None,
    }
    client = FakeClient([None, payload])  # 第 1 个响应留给 classify
    got = ext.extract_turn(client, ORIGINAL)
    assert len(got["facts"]) == 1
    assert got["facts"][0]["evidence_quote"] == REAL_FACT["evidence_quote"]
    assert "evidence_quote" in client.calls[1][1]["content"]  # prompt 里有逐字引用约束


def test_extract_off_path_has_no_evidence_field(monkeypatch):
    _switch_off(monkeypatch)
    payload = {"facts": [dict(REAL_FACT), dict(FAKE_FACT)], "summary": "s", "importance": 5.0,
               "place_tag": None, "time_tag": None}
    client = FakeClient([None, payload])
    got = ext.extract_turn(client, ORIGINAL)
    assert len(got["facts"]) == 2  # 开关关：编造 fact 也在（不丢失原行为）
    assert "evidence_quote" not in client.calls[1][1]["content"]  # prompt 不变


def test_derive_verbatim_quote_is_deterministic():
    # 整句就是原文片段 → 原样命中
    assert ext._derive_verbatim_quote("我爸周明远上个月心梗走了", ORIGINAL) == "我爸周明远上个月心梗走了"
    # fact 里含原文逐字片段 → 切句后命中
    assert ext._derive_verbatim_quote("周明远上个月心梗走了，很突然", ORIGINAL) == "周明远上个月心梗走了"
    # 完全编造：找不到逐字片段 → 空串（会被校验丢弃）
    assert ext._derive_verbatim_quote("我在谷歌总部上班", ORIGINAL) == ""


# --- ⑦ confirm 落库前接线：关时 facts 原样透传 ---

def test_submit_candidate_off_does_not_touch_facts(monkeypatch):
    _switch_off(monkeypatch)
    from memory import confirm

    captured = {}

    def fake_add(db, user_id, **kwargs):
        captured["facts"] = kwargs.get("facts")
        return SimpleNamespace(id="mem-x")

    monkeypatch.setattr(confirm._store, "add_memory", fake_add)
    monkeypatch.setattr(confirm, "confirmation_enabled", lambda: False)
    confirm.submit_candidate(None, "u1", content=ORIGINAL, facts=facts)
    assert captured["facts"] is facts
