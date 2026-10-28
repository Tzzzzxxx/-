# 组装 LangGraph（设计文档 §3.3）：
# START → extract_brief → [条件边] → ask_missing → END
#                              ↘ gather_facts → rank_and_plan → compose → END

from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from app.graph.nodes import (
    ask_missing,
    compose,
    extract_brief,
    gather_facts,
    rank_and_plan,
    route_after_extract,
)
from app.graph.state import AgentState


def build_graph():
    g = StateGraph(AgentState)
    g.add_node("extract_brief", extract_brief)
    g.add_node("ask_missing", ask_missing)
    g.add_node("gather_facts", gather_facts)
    g.add_node("rank_and_plan", rank_and_plan)
    g.add_node("compose", compose)

    g.add_edge(START, "extract_brief")
    # 条件边映射表显式写全——route 返回的字符串只能是这两处，写错立即暴露
    g.add_conditional_edges(
        "extract_brief",
        route_after_extract,
        {"ask_missing": "ask_missing", "gather_facts": "gather_facts"},
    )
    g.add_edge("ask_missing", END)
    g.add_edge("gather_facts", "rank_and_plan")
    g.add_edge("rank_and_plan", "compose")
    g.add_edge("compose", END)
    return g.compile()
