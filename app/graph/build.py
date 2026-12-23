# 组装 LangGraph（设计文档 §3.3 + M2-1 记忆节点 + M2-2 patch 入口）：
# 新生成：START → extract_brief → recall_memory → [条件边] → ask_missing → END
#                                            ↘ gather_facts → rank_and_plan → compose → remember → END
# 增量改：START(stage=modify) → patch_plan → compose → END   （只重写被改 block 的理由）

from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from app.graph.nodes import (
    MAX_ASK_ATTEMPTS,
    ask_missing,
    chitchat_reply,
    clarify_reply,
    classify_intent,
    compose,
    explain,
    extract_brief,
    gather_facts,
    patch_plan,
    rank_and_plan,
    recall_memory,
    remember,
    resolve_reference,
    route_after_classify,
    route_after_extract,
    route_after_patch,
    search_reply,
)
from app.graph.state import AgentState


def route_entry(state: dict) -> str:
    """入口分流：正在回答追问（brief 有内容但缺项）→ 直接抽取，
    分类器不该打断 slot filling；brief 完全为空或有完整需求 → 先消解指代
    再意图分类（'你好'这类消息不该被当成需求抽取）。"""
    if state.get("stage") == "clarify":
        return "extract_brief"
    brief = state.get("brief")
    # 坑：Session 新建时 brief 是空 PlanningBrief() 而非 None，必须用 is_empty()
    # 区分"用户什么都没说"和"说了一半在等回答"——否则第一条消息永远绕过分类
    if brief is not None and not brief.is_empty():
        if brief.missing_critical():
            return "extract_brief"
        asked = set(state.get("asked_extras") or [])
        attempts = state.get("ask_attempts") or {}
        if any(getattr(brief, k) is None and k not in asked
               and attempts.get(k, 0) < MAX_ASK_ATTEMPTS
               for k in ("origin", "intercity", "transport")):
            return "extract_brief"
    return "resolve_reference"


def build_graph():
    g = StateGraph(AgentState)
    g.add_node("resolve_reference", resolve_reference)
    g.add_node("classify_intent", classify_intent)
    g.add_node("chitchat_reply", chitchat_reply)
    g.add_node("clarify_reply", clarify_reply)
    g.add_node("extract_brief", extract_brief)
    g.add_node("recall_memory", recall_memory)
    g.add_node("ask_missing", ask_missing)
    g.add_node("gather_facts", gather_facts)
    g.add_node("rank_and_plan", rank_and_plan)
    g.add_node("compose", compose)
    g.add_node("remember", remember)
    g.add_node("patch_plan", patch_plan)
    g.add_node("explain", explain)
    g.add_node("search_reply", search_reply)

    # 条件入口映射表显式写全——route 返回的字符串只能是这几处，写错立即暴露
    g.add_conditional_edges(
        START, route_entry,
        {"resolve_reference": "resolve_reference", "extract_brief": "extract_brief"},
    )
    # 消解是分类的前置：本身不分支，永远往下走
    g.add_edge("resolve_reference", "classify_intent")
    g.add_conditional_edges(
        "classify_intent", route_after_classify,
        {"chitchat_reply": "chitchat_reply", "clarify_reply": "clarify_reply",
         "explain": "explain",
         "search_reply": "search_reply",
         "extract_brief": "extract_brief", "patch_plan": "patch_plan"},
    )
    g.add_edge("chitchat_reply", END)
    g.add_edge("clarify_reply", END)
    g.add_edge("search_reply", END)
    g.add_edge("extract_brief", "recall_memory")
    # 条件边映射表显式写全——route 返回的字符串只能是这两处，写错立即暴露
    g.add_conditional_edges(
        "recall_memory",
        route_after_extract,
        {"ask_missing": "ask_missing", "gather_facts": "gather_facts"},
    )
    g.add_edge("ask_missing", END)
    g.add_edge("gather_facts", "rank_and_plan")
    g.add_edge("rank_and_plan", "compose")
    g.add_edge("compose", "remember")
    g.add_edge("remember", END)
    # 增量修改的逃生口：patch 失败但识别出重规划意图 → 回 extract 重走新生成；
    # 咨询/讲解类问题 → explain（只准讲事实）；改失败 → 直接收尾，不进 compose
    g.add_conditional_edges(
        "patch_plan",
        route_after_patch,
        {"compose": "compose", "extract_brief": "extract_brief",
         "explain": "explain", "end": END},
    )
    return g.compile()
