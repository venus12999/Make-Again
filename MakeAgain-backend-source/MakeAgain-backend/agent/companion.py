"""陪伴 Agent:危机检测 → 召回记忆 → 构建提示 → 生成回复 → 回写记忆。"""
from __future__ import annotations
from agent import prompts_registry as registry

import json
import logging
import os
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

from agent import item as item_mod
from agent import note as note_mod
from agent import photo as photo_mod
from agent import todo as todo_mod
from config import get_settings
from emotion.classifier import classify
from emotion.crisis import CRISIS_MESSAGE, detect
from emotion.tone import ANALYZE, SHARED_RULE, detect_victim_signals, pick_tone
from gateway.client import LLMClient
from memory import recall, session_context, store, temporal
from memory import context_compaction as cc
from memory.async_write import schedule_memory_write
from memory.facts import facts_for_context, fastpath_enabled

SYSTEM_PROMPT = registry.get('companion.system')


def _use_pydantic_ai() -> bool:
    """USE_PYDANTIC_AI 开关：默认关闭，逐字读取环境变量，可随时回滚。"""
    return os.getenv("USE_PYDANTIC_AI", "0").strip().lower() in {"1", "true", "yes", "on"}


def _dict_text(d: dict) -> str:
    if not d:
        return "暂无"
    return "\n".join(f"- {k}: {v}" for k, v in d.items() if v)


# 照片提及关键词:模型在自然语境下(尤其温度较高时)容易漏调照片工具,
# 这里用零 LLM 的关键词兜底,保证「提到照片 → 上传卡片」稳定弹出。
_PHOTO_MENTION_HINTS = ("照片", "合照", "合影", "相片", "相册", "拍立得")


def _detect_photo_mention(message: str) -> bool:
    return any(k in (message or "") for k in _PHOTO_MENTION_HINTS)


# 「给自己写的话」提及关键词:模型漏调 note 工具时兜底弹出日记卡片(卡片零内容也能用,日记面即开)。
_NOTE_MENTION_HINTS = (
    "没说出口", "说不出口", "没来得及", "有好多话", "憋在心里", "想对你说", "想对你说的话",
    "想告诉", "好想告诉", "写给他", "写给她", "写给它", "写下来", "记下来", "不寄出的信", "想说的话",
)


def _detect_self_note_mention(message: str) -> bool:
    return any(k in (message or "") for k in _NOTE_MENTION_HINTS)


# 「待办」提及关键词:求助/功能卡住。模型漏调 todo 时,走 todo.fallback_todo 二次生成小任务(不是空卡片)。
_TODO_MENTION_HINTS = (
    "睡不着", "睡不好", "吃不下", "没胃口", "提不起劲", "空落落", "怎么才能", "走不出来",
)


def _detect_todo_mention(message: str) -> bool:
    return any(k in (message or "") for k in _TODO_MENTION_HINTS)


# 「物品」提及关键词:模型漏调物品工具时兜底弹出物品卡(纪念·keep 为主,拿不准就 keep)。
# 只收「有情感意义的实体物」信号,避开照片/写给自己/待办的重叠词。
# 注意:热路径模型(deepseek-chat)对 function calling 不稳定,兜底是物品卡触发的实际主路径,
# 故要覆盖常见纪念物名词 + 赠送/遗物/亲手做等强信号,否则「毛衣/手链」这类提法会一直漏掉。
_ITEM_MENTION_HINTS = (
    # 赠送 / 遗物 / 信物(强信号)
    "送的", "送我的", "送给我的", "给我的", "送你的", "礼物", "信物", "纪念品", "遗物", "旧物",
    # 亲手做 / 舍不得扔(强信号)
    "织的", "缝的", "留下的", "收起来", "还挂着", "还留着", "舍不得扔", "珍藏",
    # 常见纪念物(具体名词)
    "毛衣", "围巾", "手链", "项链", "戒指", "耳环", "镯子", "手表", "挂坠", "胸针",
    "玩偶", "娃娃", "毛绒", "杯子", "眼镜", "香水", "吉他", "相机", "相框", "日记本",
    "衣服", "外套", "衬衫", "帽子", "鞋子",
)


def _detect_item_mention(message: str) -> bool:
    return any(k in (message or "") for k in _ITEM_MENTION_HINTS)


def _mute_topic_enabled() -> bool:
    """D-063/D-064 P1：mute_topic 开关，默认关；逐字读环境变量，可随时回滚。"""
    return os.getenv("USE_MUTE_TOPIC", "0").strip().lower() in {"1", "true", "yes", "on"}


# G2 接线口径：config.py / memory.models.UserState / Portrait / db.info 均无专用
# mute_topics 列，且全仓无任何写入方 → NO_STATE_FIELD: 未接真实来源（不硬造 DB 列、
# 不改 models.py）。下面只提供一个「从现有请求作用域 db.info / 现有 UserState 属性
# 读值」的注入框架；无来源时恒返回 []。过滤钩子本身已在 _context_block 接好。
MUTE_STATE_SOURCE = "NO_STATE_FIELD: 未接真实来源"


def _mute_topics(db, user_id: str) -> list[str]:
    """读取用户标记为「不再提及」的话题列表（订阅现有来源，不新增列）。

    读取顺序（任一路有值即用，均来自现有对象、零 schema 变更）：
      1) db.info['mute_topics'] —— 请求作用域注入点（SecureRoute 已用 db.info 承载
         user_id / companion_id；测试可注入列表验证过滤钩子本身正确）。
      2) store.get_user_state(db, user_id).mute_topics —— 未来上游在现有 UserState
         JSON 列里落该键时自动生效；当前无此属性，读不到即为空。
    无来源 / 任意异常 → []，绝不因读 mute 列表打断对话主链路。
    """
    raw = None
    try:
        info = getattr(db, "info", None)
        if isinstance(info, dict):
            raw = info.get("mute_topics")
    except Exception:
        raw = None
    if raw is None:
        try:
            state = store.get_user_state(db, user_id)
            raw = getattr(state, "mute_topics", None) if state is not None else None
        except Exception:
            raw = None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return []
    return [t for t in (str(x or "").strip() for x in raw) if t]


def _is_muted(text: str, muted: list[str]) -> bool:
    return bool(muted) and any(t and t in text for t in muted)


def _context_block(db, user_id: str, message: str, portraits: dict, memories: list[dict], daily_pick=None) -> str:
    """上下文分层注入（P0 稳定前缀，D-063/D-064）。

    按字节稳定性分三层，拼接顺序固定：
      [稳定区] 双画像（system prompt + 场景规则由调用方 format 在最前，见 _chat_generic）
      [半稳定] 相关记忆（语义召回，每轮可能变）
      [易变] 今日主题 + 时间线（当天/每轮变）
    只调整字符串顺序，原有信息一条不丢；输出与重排前逐字一致。
    """
    stable: list[str] = []
    semi_stable: list[str] = []
    volatile: list[str] = []

    # [稳定区] 双画像
    if portraits.get("user"):
        stable.append(f"[用户画像]\n{_dict_text(portraits['user'])}")
    if portraits.get("object"):
        stable.append(f"[思念对象画像]\n{_dict_text(portraits['object'])}")

    # [半稳定] 事实即时固化快速通道（USE_FACT_FASTPATH，默认关）。
    # 开关关闭时本段完全不执行，上下文块与接线前逐字节一致；
    # 开启时把上一轮同步固化的高置信 user/object 事实直接注入，不等 Candidate 确认/画像合并。
    # 失败 swallow，绝不打断对话；不触碰压缩摘要注入（cc.maybe_compact 仍在原调用点）。
    if fastpath_enabled():
        try:
            from memory.portrait import get_fast_facts
            fast = get_fast_facts(db, user_id)
        except Exception:  # noqa: BLE001 - 注入旁路，失败即视为无快速事实
            fast = []
        if fast:
            stable.append("[刚记住的关键事实]\n" + "\n".join(f"- {x}" for x in fast[:5]))

    # [半稳定] 相关记忆（USE_MUTE_TOPIC=1 且注入源提供列表时过滤命中话题；无来源列表为空）
    muted = _mute_topics(db, user_id) if _mute_topic_enabled() else []
    if memories:
        lines = []
        for m in memories[:5]:
            e = m["entry"]
            text = (e.summary or e.content or "").strip()[:80]
            if not text:
                continue
            if _is_muted(text, muted):
                continue
            facts = facts_for_context(e.facts, min_conf=0.6, max_n=2)
            if facts:
                text += f" 【要点:{'、'.join(facts)}】"
            when = ""
            ts = getattr(e, "ts", None)
            if ts is not None:
                when = f"{ts.month}月{ts.day}日 "
            lines.append(f"- {when}TA曾说过:{text}")
        if lines:
            semi_stable.append("[相关记忆(均为TA过去的倾诉,不是此刻正在发生)]\n" + "\n".join(lines))

    # [易变] 今日主题 + 时间线
    if daily_pick and daily_pick.opening:
        volatile.append(f"[今日启发] {daily_pick.opening}")
    # 时间依据:仅在用户回想过去状态 / 讲现在状态·变化 / 带时间参照时按需注入(不常驻、不灌水)
    skip_ids = {m["entry"].id for m in memories}
    trajectory = temporal.recall_daily_summaries(db, user_id, message)
    if trajectory:
        volatile.append(trajectory)
    past_event = temporal.recall_by_time(db, user_id, message, skip_ids=skip_ids)
    if past_event:
        volatile.append(past_event)

    parts = stable + semi_stable + volatile
    return "\n\n".join(parts) if parts else "(暂无记忆)"


def _victim_context(db, user_id: str, message: str) -> list[str]:
    """聚合当前消息 + 近期记忆里的受害者信号(零 LLM 安全网)。"""
    hits = list(detect_victim_signals(message))
    for m in store.list_memories(db, user_id)[:10]:
        hits += detect_victim_signals((m.content or "") + (m.summary or ""))
    return hits


def _execute_tools(db, user_id: str, client: LLMClient, msgs: list[dict],
                   reply: str, tool_calls: list[dict]) -> tuple[str, dict | None]:
    """执行工具(本地去重判断)→ 回传结果 → 模型结合语气/画像写个性化文案。

    返回 (最终回复, 要展示的工具 payload 或 None)。供通用与失恋两条链路复用。
    """
    tool = None
    if not tool_calls:
        return reply, tool
    results = []
    for tc in tool_calls:
        name = (tc.get("function") or {}).get("name")
        if name == "suggest_photo_upload":
            r = photo_mod.execute_tool(db, user_id, tc)
        elif name == "suggest_todo_list":
            r = todo_mod.execute_tool(db, user_id, tc)
        elif name == "suggest_self_note":
            r = note_mod.execute_tool(db, user_id, tc)
        else:
            r = item_mod.execute_tool(db, user_id, tc)
        r["_tool"] = name
        results.append(r)
    msgs.append({"role": "assistant", "content": reply, "tool_calls": tool_calls})
    for i, (tc, r) in enumerate(zip(tool_calls, results)):
        # 剥离内部标记,保持回喂给模型的 tool 消息干净
        content = {k: v for k, v in r.items() if k != "_tool"}
        msgs.append({
            "role": "tool",
            "tool_call_id": tc.get("id") or f"call_{i}",
            "content": json.dumps(content, ensure_ascii=False),
        })
    final = client.chat(msgs, temperature=0.7, model=client.settings.llm_fast_model)
    reply = final.get("content") or reply
    # 取第一个要展示的动作(照片拍立得 / 物品纪念·寄存 / 待办 / 写给自己)
    for r in results:
        if not r.get("surface"):
            continue
        _t = r.get("_tool")
        if _t == "suggest_photo_upload":
            tool = photo_mod.tool_payload([r], reply)
        elif _t == "suggest_todo_list":
            tool = todo_mod.tool_payload([r], reply)
        elif _t == "suggest_self_note":
            tool = note_mod.tool_payload([r], reply)
        else:
            tool = item_mod.tool_payload([r], reply)
        if tool:
            break
    return reply, tool


def _maybe_transition_scene(db, user_id: str, message: str, session_id: str | None = None) -> dict | None:
    """U-018：生成前检测"用户进入新关系"，命中则归档旧 Journey + 新建新关系 Journey。

    归档/新建统一复用 memory.state.SceneStateMachine.apply（其 archive_and_create 分支
    调用 store.archive_companion + store.create_companion），不在此处自造逻辑。
    检测与切换全程确定性、零 LLM；任何异常都 swallow，保证对话主链路不因切换失败中断。
    """
    try:
        from memory import state as scene_state
        current = store.effective_loss_type(db, user_id)
        detection = scene_state.detect_scene_transition(db, user_id, message, current)
        if not detection.get("should_switch"):
            return None
        result = scene_state.transition_scene(
            db, user_id, detection["target_scene"], trigger=scene_state.TRIGGER_RELATIONSHIP
        )
        # 新旅程沿用本轮会话 id：对话历史与回包的 session_id 保持一致，前端可无缝续聊。
        new_id = result.get("companion_id") if isinstance(result, dict) else None
        if new_id:
            # SecureRoute 在请求开始时把 db.info["companion_id"] 钉成旧陪伴，且 ManagedSession
            # 的 do_orm_execute 会按它自动过滤所有 scoped 模型。切换后必须把本请求的 scope
            # 指针挪到新陪伴：否则同一请求里 get_current_companion()/画像读取仍命中已归档
            # 旧对象，路由层事后校验还会误报 COMPANION_CHANGED。只改 chat 路径，不影响
            # interview/显式 transition_scene 的既有调用语义（GAP-V3 归 B 包处理）。
            db.info["companion_id"] = new_id
            if session_id:
                store.update_companion(db, new_id, chat_session_id=session_id)
        return result
    except Exception:
        return None


def chat(db, user_id: str, message: str, client: LLMClient, session_id: str | None = None, no_tools: bool = False) -> dict:
    """陪伴入口:按丧失类型路由到对应场景引擎。

    - breakup(分手):走失恋 CBT 引擎(会话开场重估 + 认知重构 + 会话内门控)。
    - loved_one(亲友离世):走哀伤双过程引擎(六维信号重估 + 意义重建 + 内疚/纪念)。
    - pet(宠物离世):走宠物哀伤引擎(六维信号重估 + 给哀伤正名 + 安乐内疚/纪念)。
    - 其余:走通用陪伴引擎(保持原有行为)。

    no_tools=True 表示本轮是工具动作的收尾(前端「确定/取消」后补的那句),
    不再触发工具卡片,只生成一句自然的回应。

    USE_PYDANTIC_AI=1 时路由到 agent_v2 的 pydantic-ai typed-tools 编排;
    默认关闭,关闭时下面的原有逻辑逐字节不变。

    U-018：路由前先做一次确定性的"进入新关系"检测；未命中时无任何写操作。
    """
    _maybe_transition_scene(db, user_id, message, session_id)
    if _use_pydantic_ai():
        from agent.agent_v2 import chat_v2
        return chat_v2(db, user_id, message, client, session_id, no_tools=no_tools)
    store.get_or_create_user(db, user_id)
    lt = store.effective_loss_type(db, user_id)
    if lt == "breakup":
        from agent.breakup import breakup_chat
        return breakup_chat(db, user_id, message, client, session_id, no_tools=no_tools)
    if lt == "loved_one":
        from agent.loved_one import loved_one_chat
        return loved_one_chat(db, user_id, message, client, session_id, no_tools=no_tools)
    if lt == "pet":
        from agent.pet import pet_chat
        return pet_chat(db, user_id, message, client, session_id, no_tools=no_tools)
    return _chat_generic(db, user_id, message, client, session_id, no_tools=no_tools)


# ---- W0/H1: 危机闭环接线（USE_CRISIS_FLOW 默认关）------------------------------
# 关闭时 _detect_crisis 直接返回 detect(message)，与旧路径逐字节一致；开启时只做
# 增量：调 detect_with_flow 取事件 → crisis_store 独立会话真提交 → 扩展字段挂在
# crisis["flow"]。用户可见 reply 仍是 CRISIS_MESSAGE，硬门槛行为不变；任何失败
# swallow，绝不因为落库问题破坏危机话术返回。
def _crisis_flow_enabled() -> bool:
    return os.getenv("USE_CRISIS_FLOW", "0").strip().lower() in {"1", "true", "yes", "on"}


def _detect_crisis(db, user_id: str, message: str, session_id: str | None) -> dict:
    """硬门槛检测；开关开启时叠加危机闭环（分级/确认/冷却/事件持久化）。"""
    base = detect(message)  # 原硬门槛永远先算：非危机 / 开关关闭逐字节走旧路径
    if not base["is_crisis"] or not _crisis_flow_enabled():
        return base
    try:
        from emotion.crisis import detect_with_flow
        from memory import crisis_store

        flow = detect_with_flow(message, user_id, session_id=session_id)
        # 只增量扩展字段：level/hit/is_crisis 不变，也不替换用户可见的 CRISIS_MESSAGE。
        base = dict(base)
        base["flow"] = {k: v for k, v in flow.items()
                        if k not in ("level", "hit", "is_crisis")}
        event = flow.get("event")
        if event:
            # crisis_store 内部用 _RawSessionLocal 独立会话真提交，绕开 managed
            # session 只 flush 不 commit 的坑（D-070 同类坑）；其自身已 swallow 异常。
            # 这里再包一层：落库失败只丢持久化，不影响已算好的内存闭环字段与话术。
            try:
                crisis_store.save_crisis_event(event, db=db)
            except Exception as exc:
                logger.warning("crisis event persistence failed (non-blocking): %s", exc)
    except Exception as exc:
        logger.warning("crisis flow wiring failed (non-blocking): %s", exc)
    return base


def _chat_generic(db, user_id: str, message: str, client: LLMClient, session_id: str | None = None, no_tools: bool = False) -> dict:
    # 1. 危机前置检测(硬门槛,不可绕过)
    crisis = _detect_crisis(db, user_id, message, session_id)
    if crisis["is_crisis"]:
        session_context.append_turn(user_id, "user", message, session_id)
        session_context.append_turn(user_id, "assistant", CRISIS_MESSAGE, session_id)
        store.save_chat_turn(db, user_id, session_id, message, CRISIS_MESSAGE)
        return {"reply": CRISIS_MESSAGE, "crisis": crisis, "emotion": None, "recalled": 0}

    # 2. 召回记忆 + 画像
    portraits = {
        "user": store.get_portrait(db, user_id, "user"),
        "object": store.get_portrait(db, user_id, "object"),
    }
    # 最近几轮对话作为「已在聊」参照:已在其中的记忆不再重复注入(克制重复引用)
    turns = session_context.get_turns(user_id, session_id)
    # USE_CONTEXT_COMPACTION=1 时：长对话超阈值则压缩旧轮次+注入摘要（PI算法移植）。
    # 失败/关闭时 turns 不变，逐字节回退原行为。
    summary_block = None
    turns, summary_block = cc.maybe_compact(db, user_id, session_id, turns, client)
    # 「正在聊」的判据用最近 1 轮,而不是整个 session 历史:
    # 用全部 6 轮会让跨天/重新打开 App 后的回忆被误判为"刚聊过"而永久召回不到。
    recent_text = " ".join(t["content"] for t in turns[-1:])
    memories = recall.recall(db, user_id, message, recent_text=recent_text)

    # 今日主题(若当天已选):注入上下文,让对话延续当天主题
    offset = get_settings().timezone_offset_hours
    date_key = (datetime.now() + timedelta(hours=offset)).strftime("%Y-%m-%d")
    daily_pick = store.get_daily_pick(db, user_id, date_key)

    # 3. 构建提示并生成(热路径:非推理模型,保证语音场景首字延迟)
    tone = pick_tone(db, user_id, message=message)
    context_block = _context_block(db, user_id, message, portraits, memories, daily_pick)
    prompt = SYSTEM_PROMPT.format(
        tone=tone["prompt"], rule=SHARED_RULE, context=context_block,
    )
    if tone["tone"] == ANALYZE:
        victim = _victim_context(db, user_id, message)
        if victim:
            prompt += (
                f"\n\n[安全边界] 检测到用户在被伤害情境({', '.join(victim)}),"
                "本次分析不做任何归咎于用户的表述,转为共情 + 识别不健康关系 + 重建自我。"
            )
    msgs = [{"role": "system", "content": prompt}]
    if summary_block:
        # 压缩摘要作为 system 消息注入（PI: system + summary + kept messages）
        msgs.append({"role": "system", "content": "[此前对话摘要]\n" + summary_block})
    msgs += turns + [{"role": "user", "content": message}]
    tools = None if no_tools else [item_mod.ITEM_RITUAL_TOOL, photo_mod.PHOTO_UPLOAD_TOOL,
                                   todo_mod.TODO_LIST_TOOL, note_mod.SELF_NOTE_TOOL]
    result = client.chat(
        msgs, temperature=0.7, model=client.settings.llm_fast_model, tools=tools,
    )

    reply = result.get("content") or ""
    reply, tool = _execute_tools(db, user_id, client, msgs, reply, result.get("tool_calls") or [])

    # 规则兜底:模型漏调照片工具时(自然语境 + 高温度下常见),只要用户明确提到照片,
    # 就直接弹出上传卡片,不依赖模型触发。标题留空,前端/后端各自有默认兜底文案。
    if not no_tools:
        if tool is None and _detect_photo_mention(message):
            tool = photo_mod.tool_payload([{"surface": True, "photo_title": "", "scene_description": ""}], reply)
        if tool is None and _detect_self_note_mention(message):
            tool = note_mod.tool_payload([{"surface": True, "target": "self", "opening": ""}], reply)
        if tool is None and _detect_todo_mention(message):
            tool = todo_mod.fallback_todo(db, user_id, client, message, reply)
        if tool is None and _detect_item_mention(message):
            tool = item_mod.tool_payload([{"surface": True, "intent": "keep", "item_name": "", "item_description": ""}], reply)

    # 4. 异步回写记忆:抽取事实/情绪 + 落库放到后台线程,不阻塞本轮回复。
    #    情绪仍用轻量词典法即时返回给前端展示,完整抽取走后台。
    schedule_memory_write(user_id, message)
    # 同步写临时会话上下文(纯内存,下一轮立即可见,不等异步回写)
    session_context.append_turn(user_id, "user", message, session_id)
    session_context.append_turn(user_id, "assistant", reply, session_id)
    # 同步落库聊天历史(user + assistant 各一条,精确到分钟,保证历史立即可见)
    store.save_chat_turn(db, user_id, session_id, message, reply)

    # 情绪分类：golden set 实测 hy4 准确率 0.963 vs 词典 0.444（+51.9pp），故默认用 LLM 分类。
    # 显式设 USE_LLM_EMOTION=0/off 可关闭回退词典（如离线/省成本场景）；异常也自动回退。
    import os as _os
    _emo_flag = _os.getenv("USE_LLM_EMOTION", "1").strip().lower()
    _emo_enabled = _emo_flag not in ("0", "false", "no", "off")
    _emo_client = client if _emo_enabled else None
    try:
        emotion_result = classify(message, _emo_client)
    except Exception:
        emotion_result = classify(message)
    return {
        "reply": reply,
        "crisis": crisis,
        "emotion": emotion_result,
        "recalled": len(memories),
        "tone": tone["tone"],
        "tool": tool,
        "usage": result.get("usage"),
        "memory_context": context_block,
    }
