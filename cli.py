# 无前端的调试入口（设计文档 §10）
# 用法：python cli.py "西安3天带6岁孩子，预算3000，别太累"
# provider 由 .env 的 LLM_PROVIDER 决定（mock = 不打真实 API）

import asyncio
import sys

from langchain_core.messages import HumanMessage

from app.graph.build import build_graph
from app.graph.state import AgentState
from app.models.brief import PlanningBrief


async def main() -> None:
    query = sys.argv[1] if len(sys.argv) > 1 else input("说说你的旅行需求: ")
    graph = build_graph()
    state: AgentState = await graph.ainvoke({
        "messages": [HumanMessage(content=query)],
        "brief": PlanningBrief(),
        "candidates": [],
        "plan": None,
        "memory_hits": [],
        "stage": "new",
        "errors": [],
        "gather_meta": {},
        "sources": [],
    })

    if state.get("stage") == "clarify":
        print(f"\n[追问] {state['messages'][-1].content}")
        return

    plan = state.get("plan")
    if plan is None:
        print("\n[未能生成行程]")
        for e in state.get("errors", []):
            print(f"  - {e}")
        return

    if state.get("errors"):
        print("[降级提示]")
        for e in state["errors"]:
            print(f"  - {e}")
    print(plan.model_dump_json(indent=2))

    # 人类可读摘要
    print("\n=== 行程摘要 ===")
    for d in plan.days:
        head = f"Day {d.date}" if d.date else "Day ?"
        if d.weather:
            head += f"（{d.weather.day_weather} {d.weather.day_temp}°）"
        print(head)
        for b in d.blocks:
            print(f"  {b.start}-{b.end}  {b.reason or '(待写理由)'}")
    if plan.estimated_cost is not None:
        print(f"预计花费：约 {plan.estimated_cost:.0f} 元")


if __name__ == "__main__":
    asyncio.run(main())
