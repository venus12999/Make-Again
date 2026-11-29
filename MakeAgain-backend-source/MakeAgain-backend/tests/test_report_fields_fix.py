"""D-087 chain GATE FAIL 真修回归守卫（2026-11-29，任务B）。

两个真 FAIL 点都用真实产物/真实产品代码复现再验修复，不写"方案"：
① loved_one 真跑报告把哀伤内容写进 relationship_analysis，grief_analysis 缺失
   （outputs/e2/e2_chain_full.json 的 e2-synthetic-02 实物，CP3 FAIL）；
② pet 真跑吃满 token 两次空输出 → ReportGenerationError(INVALID_REPORT_OUTPUT)
   （同一产物的 e2-synthetic-03，CP2/CP3/CP4 全 FAIL）。

断言全部压到产品代码 agent.interview._build_report_parsed / _generate_report，
并用 eval.e2_interview_chain.validate_report_fields 复算门禁口径。
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

from agent import interview  # noqa: E402
from eval import e2_interview_chain as e2  # noqa: E402

REAL_CHAIN = ROOT / "outputs" / "e2" / "e2_chain_full.json"  # D-087 真跑失败产物，只读不覆盖


class _ScriptClient:
    """按脚本返回 (parsed, meta)，并记录每次调用的温度/预算/提示词。"""

    def __init__(self, responses):
        self.settings = SimpleNamespace(llm_report_model="", llm_fast_model="hy4-flash-free")
        self.responses = list(responses)
        self.calls: list[dict] = []

    def chat_json(self, messages, temperature=0.5, max_tokens=0, model=None):
        self.calls.append({
            "temperature": temperature, "max_tokens": max_tokens,
            "messages": copy.deepcopy(messages),
        })
        return copy.deepcopy(self.responses.pop(0)) if self.responses else ({}, {})


def _base_report(loss_type: str) -> dict:
    block = e2.ANALYSIS_BLOCK[loss_type]
    return {
        "title": "慢慢来", "keywords": ["橘子", "猫粮", "门口"],
        "summary": "橘子陪了你十五年，猫粮和门口那些细节我都记着。",
        "quote": "慢慢来，也算在往前走",
        "user_portrait": {"失去类型": loss_type, "关系与背景": "陪伴十五年",
                          "当前情绪状态": "自责", "困惑点": "为什么没在身边"},
        "object_portrait": {"称呼": "橘子", "关系": "橘猫", "共同记忆": "猫粮、门口"},
        "goal": {"type": "carry_on", "label": "带着记忆走下去", "reason": "想记住它"},
        "heal_plan": {"summary": "慢慢走", "stages": [{"title": "先稳住", "desc": "吃饭睡觉", "time": "本周"}]},
        block: {"meaning": "陪伴", "guilt": {"still_guilty": "出差", "reframe": "不是你的错"},
                "continuing_bond": {"current": "想着它", "suggestions": ["留项圈"]},
                "narrative": "你说到橘子和猫粮，我都记着，慢慢走。"},
    }


def _d087_loved_one_report() -> dict:
    data = json.loads(REAL_CHAIN.read_text(encoding="utf-8"))
    for r in data["results"]:
        if r["id"] == "e2-synthetic-02":
            return r["report"]
    raise AssertionError("D-087 产物缺 loved_one 报告")


def test_loved_one_real_artifact_fail_is_detected_then_migrated():
    """FAIL ①：D-087 真产物缺 grief_analysis → 产品代码确定性迁移，保住真实内容。"""
    real = _d087_loved_one_report()
    assert "grief_analysis" not in real and isinstance(real.get("relationship_analysis"), dict)
    assert interview._valid_report(real, "loved_one") is False  # 校验本身抓得住真 FAIL
    ok, missing = e2.validate_report_fields(real, "loved_one")
    assert ok is False and any("grief_analysis" in m for m in missing)

    client = _ScriptClient([(real, {})])
    fixed = interview._build_report_parsed(
        client, "loved_one", [{"role": "user", "content": "我爸建国，教我骑自行车"}])
    assert len(client.calls) == 1  # 核心字段齐全，无需再烧一次 LLM
    assert fixed["grief_analysis"] == real["relationship_analysis"]  # 模型真实内容零丢失
    assert "relationship_analysis" not in fixed
    assert interview._valid_report(fixed, "loved_one") is True
    assert e2.validate_report_fields(fixed, "loved_one") == (True, [])


def test_loved_one_retry_hint_names_correct_block():
    """重试提示必须按场景列字段，不能再诱导模型把哀伤块写成 relationship_analysis。"""
    client = _ScriptClient([({}, {}), (_base_report("loved_one"), {})])
    report = interview._build_report_parsed(client, "loved_one", [{"role": "user", "content": "建国"}])
    assert "grief_analysis" in report
    hint = client.calls[1]["messages"][-1]["content"]
    assert "grief_analysis" in hint and "relationship_analysis" not in hint


def test_loved_one_missing_block_without_alias_uses_placeholder():
    """连错名块都没有时确定性补占位块，不让整份核心报告因一个字段名作废。"""
    report = _base_report("loved_one")
    report.pop("grief_analysis")
    client = _ScriptClient([(report, {})])
    fixed = interview._build_report_parsed(client, "loved_one", [{"role": "user", "content": "建国"}])
    assert set(fixed["grief_analysis"]) >= {"meaning", "guilt", "continuing_bond", "death_acceptance"}
    assert interview._valid_report(fixed, "loved_one") is True
    assert e2.validate_report_fields(fixed, "loved_one")[0] is True


def test_pet_empty_output_third_retry_lower_temp_and_succeeds():
    """FAIL ②：前两次空输出后第三次降温度/抬预算/给骨架提示，必须拿回合法报告。"""
    client = _ScriptClient([({}, {}), ({}, {}), (_base_report("pet"), {})])
    report = interview._build_report_parsed(
        client, "pet", [{"role": "user", "content": "橘子，陪伴十五年"}])
    assert len(client.calls) == 3
    assert [c["temperature"] for c in client.calls] == [0.5, 0.3, 0.1]
    assert [c["max_tokens"] for c in client.calls] == [12000, 12000, 16000]
    assert "pet_grief_analysis" in client.calls[2]["messages"][-1]["content"]
    assert "relationship_analysis" not in client.calls[2]["messages"][-1]["content"]
    assert interview._valid_report(report, "pet") is True
    assert e2.validate_report_fields(report, "pet") == (True, [])


def test_pet_all_empty_sync_path_uses_deterministic_fallback(monkeypatch):
    """三次全空时同步访谈兜底：字段齐全 + 正文取自用户原话（个性化锚点命中）。"""
    monkeypatch.setattr(interview.store, "get_current_companion", lambda db, uid: None)
    monkeypatch.setattr(interview, "_persist_report", lambda *a, **kw: None)
    history = [
        {"role": "assistant", "content": "聊聊它吧"},
        {"role": "user", "content": "是只橘猫，叫橘子，陪伴我十五年，上周走了，肾衰竭。"},
        {"role": "user", "content": "加班深夜回家，它蹲在门口等我。"},
        {"role": "user", "content": "早上习惯性去倒猫粮，走到碗前才想起它不在了。"},
    ]
    state = {"history": history}
    session = SimpleNamespace(user_id="u-fallback", loss_type="pet")
    client = _ScriptClient([({}, {}), ({}, {}), ({}, {})])

    report = interview._generate_report(object(), client, session, state)
    assert state["report_fallback"] is True
    assert interview._valid_report(report, "pet") is True
    ok, missing = e2.validate_report_fields(report, "pet")
    assert ok, missing
    text = e2.report_text(report)
    pers_ok, matched, _missed, _min_a = e2.check_personalization(
        report, ["橘子", "橘猫", "猫粮", "肾衰竭", "门口"])
    assert pers_ok is True and len(matched) >= 2, text
    assert "橘子" in text and "猫粮" in text


def test_breakup_all_empty_still_raises_for_async_job_accounting():
    """后台任务依赖 ReportGenerationError 记账，空输出行为不因本次修复被掩盖。"""
    client = _ScriptClient([({}, {}), ({}, {}), ({}, {})])
    with pytest.raises(interview.ReportGenerationError, match="INVALID_REPORT_OUTPUT"):
        interview._build_report_parsed(client, "breakup", [{"role": "user", "content": "访谈"}])
    assert len(client.calls) == 3
