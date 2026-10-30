"""统一意图分类（classify_intent）与路由（route_after_classify）测试。
背景（2026-10-30 用户要求）：此前四条入口全是"修改分支失败后的逃生口"，
"你好/你是什么模型"也被拉回"想去哪个城市"——寒暄没有出口。"""
import pytest
from langchain_core.messages import HumanMessage

import app.graph.nodes as nodes
from app.graph.nodes import (
    PlanningBrief,
    chitchat_reply,
    classify_intent,
    route_after_classify,
)
from app.llm import LLMError


def _state(text: str, plan=None, brief=None) -> dict:
    return {"messages": [HumanMessage(content=text)], "plan": plan,
            "brief": brief or PlanningBrief()}


@pytest.mark.anyio
async def test_greeting_is_chitchat_without_llm():
    """寒暄走启发式，不花 LLM 调用。"""
    out = await classify_intent(_state("你好"))
    assert out["intent"] == "chitchat"


@pytest.mark.anyio
async def test_identity_question_is_chitchat():
    out = await classify_intent(_state("你是什么模型，你能干什么"))
    assert out["intent"] == "chitchat"


@pytest.mark.anyio
async def test_llm_intent_ask(monkeypatch):
    """LLM 分类出 ask → 路由进 explain。"""
    async def fake_chat_json(system, user):
        return {"intent": "ask"}

    monkeypatch.setattr(nodes, "chat_json", fake_chat_json)
    plan = object()  # 有行程即可，explain 节点自己处理类型
    out = await classify_intent(_state("介绍一下下一个地点", plan=plan))
    assert out["intent"] == "ask"
    assert route_after_classify({**out, "plan": plan}) == "explain"


@pytest.mark.anyio
async def test_llm_failure_falls_back_to_heuristics(monkeypatch):
    """LLM 挂掉 → 启发式兜底：介绍类 → ask；换城市 → new_trip。"""
    async def boom(system, user):
        raise LLMError("down")

    monkeypatch.setattr(nodes, "chat_json", boom)
    plan = object()
    out = await classify_intent(_state("介绍一下西藏博物馆", plan=plan))
    assert out["intent"] == "ask"
    out = await classify_intent(_state("重新规划，改去成都", plan=plan))
    assert out["intent"] == "new_trip"


def test_route_without_plan_forces_extract():
    """没有行程时 modify/ask 都进 extract（explain/patch 需要行程存在）。"""
    assert route_after_classify({"intent": "modify", "plan": None}) == "extract_brief"
    assert route_after_classify({"intent": "ask", "plan": None}) == "extract_brief"
    assert route_after_classify({"intent": "chitchat", "plan": None}) == "chitchat_reply"
    assert route_after_classify({"intent": "modify", "plan": object()}) == "patch_plan"
    assert route_after_classify({"intent": "new_trip", "plan": object()}) == "extract_brief"


@pytest.mark.anyio
async def test_chitchat_reply_fallback():
    """寒暄回复 LLM 失败 → 固定文案兜底，会话状态放回可继续规划。"""
    out = await chitchat_reply({"messages": [HumanMessage(content="你好")],
                                "plan": None})
    assert out["messages"][0].content
    assert out["stage"] == "new"
