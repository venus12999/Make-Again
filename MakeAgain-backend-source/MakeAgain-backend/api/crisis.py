"""U-004 · 危机事件端点（只读列表 + 确认轮 POST）。

鉴权完全复用 api/security.py 的 SecureRoute（token → user_id、owner 校验），
不自造鉴权；用户身份一律取 `db.info["user_id"]`，不信任 query/body 里的 user_id。
事件数据来自 memory/crisis_store.py 的 SQLite 持久化，不再是 WP4 的进程内内存表。

任务 B：POST /confirm 把 emotion/crisis_flow.py 的 confirm_crisis 接上 HTTP。
writeback 用 functools.partial 绑定 SecureRoute 的请求会话：update_event_state 在同一
会话里 SELECT+UPDATE+flush，由请求末 db.finish() 真提交，避开独立会话在非 remote 写
路由里与 BEGIN IMMEDIATE 抢 SQLite 写锁（database is locked → 静默丢库）的坑。
不改 emotion/、routes.py、main.py —— 门禁/路由挂载由 D-083 完成，此处只加端点。
"""
from __future__ import annotations

from functools import partial

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from api.security import SecureRoute
from emotion.crisis_flow import confirm_crisis
from memory import crisis_store
from memory.crisis_store import list_crisis_events
from memory.db import get_session

router = APIRouter(prefix="/api/crisis", route_class=SecureRoute)


class ConfirmReq(BaseModel):
    """确认轮请求体。身份只取 db.info['user_id']；body 里的 user_id 由 SecureRoute 拒绝。"""

    safe: bool
    # 兼容占位：真实定位以 crisis_flow 内存 pending 事件 id 为准（emotion/ 不在写作用域，
    # confirm_crisis 不暴露 event_ref 入参），故 body 传值不参与身份与定位决策。
    event_ref: str | None = None
    # SecureRoute 从原始 body 读取 request_id 做幂等回执，这里只声明以便契约可见。
    request_id: str | None = None


@router.get("/events")
def crisis_events(limit: int = 100, state: str | None = None, db=Depends(get_session)):
    """列出当前登录用户的危机事件（新→旧）。只回本人数据。

    R3：新增可选 ``state`` 精确过滤（pending_confirm / confirmed_safe / escalated），
    便于查确认后的 closed 事件；不传时行为与契约逐字节不变（SecureRoute 鉴权不变）。
    """
    uid = str(db.info["user_id"])
    events = list_crisis_events(db, uid, limit=limit, state=state)
    return {"ok": True, "events": events, "count": len(events)}


@router.post("/confirm")
def crisis_confirm(req: ConfirmReq, db=Depends(get_session)):
    """确认轮：safe=False → escalated（人工复核），safe=True → confirmed_safe。

    身份只取 SecureRoute 注入的 db.info['user_id']；USE_CRISIS_FLOW 显式关时
    confirm_crisis 零回写、无 pending 早退（SecureRoute 统一转 422，回包无 state 字段）。
    回写失败由 crisis_store / crisis_flow 两层 swallow，话术与 200 回包不受影响。
    """
    uid = str(db.info["user_id"])
    result = confirm_crisis(
        uid,
        safe=req.safe,
        writeback=partial(crisis_store.update_event_state, db=db),
    )
    if not result.get("ok"):
        return result  # SecureRoute: ok=False → 422 OPERATION_REJECTED（no_pending_confirm）
    ev = result["event"]
    return {
        "ok": True,
        "event_id": ev.get("event_id") or ev.get("id"),
        "state": ev["state"],
        "review_required": bool(ev.get("review_required")),
    }
