# 组装 LangGraph（设计文档 §3.3 + M2-1 记忆节点）：
# START → extract_brief → recall_memory → [条件边] → ask_missing → END
#                                        ↘ gather_facts → rank_and_plan → compose → remember → END

from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from app.graph.nodes import (
    ask_missing,
    compose,
    extract_brief,
    gather_facts,
    rank_and_plan,
    recall_memory,
    remember,
    route_after_extract,
)
from app.graph.state import AgentState


def build_graph():
    g = StateGraph(AgentState)
    g.add_node("extract_brief", extract_brief)
    g.add_node("recall_memory", recall_memory)
    g.add_node("ask_missing", ask_missing)
    g.add_node("gather_facts", gather_facts)
    g.add_node("rank_and_plan", rank_and_plan)
    g.add_node("compose", compose)
    g.add_node("remember", remember)

    g.add_edge(START, "extract_brief")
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
    return g.compile()
