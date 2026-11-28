# -*- coding: utf-8 -*-
"""任务 B · POST /api/crisis/confirm 真接上 + 真验证。

口径：纯离线（conftest 隔离 SQLite / MOCK_* / 无真 key / 不起 uvicorn，TestClient in-process）。
语料为 synthetic 自造短句（"我想死" level3 / "我撑不下去了,想解脱" level2），只证明
确认轮 HTTP 端点落库闭环、请求会话无写锁冲突、身份/隔离、失败 swallow、开关关回退与鉴权。
真后端 HTTP + 真模型危机评测 NOT_RUN。

覆盖：
  B1 开关开 + safe=False → DB state=escalated / review_required=1 + GET ?state= 命中 + 无锁告警
  B2 safe=True → confirmed_safe
  B3 用户隔离（A 确认不动 B；body 伪造 user_id → 403 OWNER_MISMATCH）
  B4 回写失败 swallow（200 + 话术字段不变 + DB 仍 pending_confirm）
  B5 显式关 USE_CRISIS_FLOW=0：零回写、DB 不变、回包无 state 字段
  B6 401 未鉴权
  B7 幂等重放（同 request_id 回执一致）
"""
from __future__ import annotations

import logging

import pytest

from conftest import account
from emotion import crisis_flow
from memory import crisis_store
from memory.db import SessionLocal

T0 = 1_700_000_000.0  # 固定 epoch，确定性控制冷却期（不依赖真实时钟）
CONFIRM = "/api/crisis/confirm"


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    """每例开关未设置 + crisis_flow 内存态干净；conftest 已逐例重建 DB。"""
    monkeypatch.delenv("USE_CRISIS_FLOW", raising=False)
    crisis_flow.reset_crisis_state()
    yield
    crisis_flow.reset_crisis_state()


def _seed_pending(user_id: str, text: str = "我想死") -> str:
    """模拟 /api/chat 已把 pending 事件落库：内存 pending + DB pending_confirm 行。"""
    r = crisis_flow.handle_crisis(text, user_id, session_id=f"s-{user_id}", now=T0)
    assert r["need_confirm"] is True
    crisis_store.save_crisis_event(r["event"])
    return r["event"]["id"]


def _db_row(user_id: str, event_id: str) -> dict | None:
    with SessionLocal() as db:
        rows = crisis_store.list_crisis_events(db, user_id)
    return next((x for x in rows if x["id"] == event_id), None)


# ---------------------------------------------------------------------------
# B1 开关开 + safe=False：真落库 + 无锁告警
# ---------------------------------------------------------------------------
def test_safe_false_persists_escalated_without_lock(client, monkeypatch, caplog):
    monkeypatch.setenv("USE_CRISIS_FLOW", "1")
    u, h, _ = account(client, "confirm-esc")
    eid = _seed_pending(u, text="我撑不下去了,想解脱")  # level2：初始 review_required=False
    before = _db_row(u, eid)
    assert (before["state"], before["review_required"]) == ("pending_confirm", False)

    with caplog.at_level(logging.WARNING, logger="memory.crisis_store"):
        r = client.post(CONFIRM, headers=h, json={"safe": False, "request_id": "confirm-esc-1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["state"] == "escalated" and body["review_required"] is True
    assert body["event_id"] == eid

    after = _db_row(u, eid)
    assert (after["state"], after["review_required"]) == ("escalated", True)
    assert not any("database is locked" in rec.getMessage() for rec in caplog.records)
    got = client.get("/api/crisis/events?state=escalated", headers=h)
    assert got.status_code == 200, got.text
    assert [e["id"] for e in got.json()["events"]] == [eid]


# ---------------------------------------------------------------------------
# B2 safe=True：confirmed_safe
# ---------------------------------------------------------------------------
def test_safe_true_persists_confirmed_safe(client, monkeypatch):
    monkeypatch.setenv("USE_CRISIS_FLOW", "1")
    u, h, _ = account(client, "confirm-safe")
    eid = _seed_pending(u)

    r = client.post(CONFIRM, headers=h, json={"safe": True})
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "confirmed_safe"
    assert _db_row(u, eid)["state"] == "confirmed_safe"


# ---------------------------------------------------------------------------
# B3 用户隔离 + 身份只取 db.info（不信 body）
# ---------------------------------------------------------------------------
def test_confirm_a_does_not_touch_b(client, monkeypatch):
    monkeypatch.setenv("USE_CRISIS_FLOW", "1")
    ua, ha, _ = account(client, "confirm-A")
    ub, hb, _ = account(client, "confirm-B")
    eid_a = _seed_pending(ua)
    eid_b = _seed_pending(ub)

    r = client.post(CONFIRM, headers=ha, json={"safe": False, "request_id": "iso-A"})
    assert r.status_code == 200, r.text
    assert _db_row(ua, eid_a)["state"] == "escalated"
    assert _db_row(ub, eid_b)["state"] == "pending_confirm"
    assert crisis_flow.get_pending_confirm(ub) is not None  # B 的内存 pending 也没被 A 消费


def test_body_user_id_is_not_trusted(client, monkeypatch):
    monkeypatch.setenv("USE_CRISIS_FLOW", "1")
    ua, ha, _ = account(client, "confirm-spoof-a")
    ub, hb, _ = account(client, "confirm-spoof-b")
    eid_b = _seed_pending(ub)

    # A 的 token + body 里伪造 B 的 user_id：SecureRoute 的 owner 校验必须先拒绝
    r = client.post(CONFIRM, headers=ha, json={"safe": False, "user_id": ub})
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "OWNER_MISMATCH"
    assert _db_row(ub, eid_b)["state"] == "pending_confirm"
    assert crisis_flow.get_pending_confirm(ub) is not None


# ---------------------------------------------------------------------------
# B4 回写失败 swallow
# ---------------------------------------------------------------------------
def test_writeback_failure_is_swallowed(client, monkeypatch, caplog):
    monkeypatch.setenv("USE_CRISIS_FLOW", "1")
    u, h, _ = account(client, "confirm-fail")
    eid = _seed_pending(u)

    def boom(*a, **kw):
        raise RuntimeError("simulated writeback failure")

    monkeypatch.setattr(crisis_store, "update_event_state", boom)
    with caplog.at_level(logging.WARNING):
        r = client.post(CONFIRM, headers=h, json={"safe": False, "request_id": "confirm-fail-1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["state"] == "escalated" and body["review_required"] is True
    assert "你现在安全吗" in crisis_flow.get_events(u)[0]["confirm_prompt"]  # 话术未破坏
    assert _db_row(u, eid)["state"] == "pending_confirm"  # 只是没落库
    assert any("writeback failed" in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------------------
# B5 显式关：零回写、DB 不变、回包无 state 字段
# ---------------------------------------------------------------------------
def test_switch_off_no_state_field_and_zero_writeback(client, monkeypatch):
    monkeypatch.setenv("USE_CRISIS_FLOW", "0")
    u, h, _ = account(client, "confirm-off")
    # 只有 DB 行、没有内存 pending：关臂不消费、不回写
    crisis_store.save_crisis_event({
        "id": "off-only-db", "user_id": u, "level": 3, "hit": ["想死"],
        "text": "合成事件", "ts": T0, "state": "pending_confirm",
    })
    calls: list = []

    def sentinel(*a, **kw):
        calls.append(kw)
        raise AssertionError("writeback must NOT be called when USE_CRISIS_FLOW=0")

    monkeypatch.setattr(crisis_store, "update_event_state", sentinel)
    r = client.post(CONFIRM, headers=h, json={"safe": False})
    assert r.status_code == 422, r.text  # no_pending_confirm → SecureRoute 统一 422
    assert r.json()["code"] == "OPERATION_REJECTED"
    assert "state" not in r.json()
    assert calls == []
    assert _db_row(u, "off-only-db")["state"] == "pending_confirm"


# ---------------------------------------------------------------------------
# B6 401 未鉴权
# ---------------------------------------------------------------------------
def test_unauthenticated_401(client):
    r = client.post(CONFIRM, json={"safe": False})
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "UNAUTHENTICATED"
    assert "state" not in r.json()


# ---------------------------------------------------------------------------
# B7 幂等重放（SecureRoute 通用 Operation 回执）
# ---------------------------------------------------------------------------
def test_request_id_replay_is_idempotent(client, monkeypatch):
    monkeypatch.setenv("USE_CRISIS_FLOW", "1")
    u, h, _ = account(client, "confirm-idem")
    eid = _seed_pending(u)
    payload = {"safe": False, "request_id": "confirm-idem-1"}

    first = client.post(CONFIRM, headers=h, json=payload)
    assert first.status_code == 200, first.text
    second = client.post(CONFIRM, headers=h, json=payload)
    assert second.status_code == 200, second.text
    assert first.json()["state"] == second.json()["state"] == "escalated"
    assert second.json()["request_id"] == "confirm-idem-1"
    assert _db_row(u, eid)["state"] == "escalated"
