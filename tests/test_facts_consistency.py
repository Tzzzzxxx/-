# M1-6 验收核心：事实一致率 100%
# 独立审计器：不 import 生成侧的 _sanitize_reasons，自己重新比对——
# 审计和被审计用同一份代码等于没审计。
#
# 口径（设计文档 §11）：TripPlan 里出现的每个数字，必须能追溯到工具原值。
# 因为 Block 只存 poi_id，展示值天然回查事实层——所以审计点是 reason 文案
# 和 alternates：reason 里出现的数字 ⊆ 该 POI 的 {rating, price_avg} ∪ 当天天气温度。
#
# LLM_PROVIDER 由 .env 决定：mock 全离线可跑 CI；切 deepseek 后同一套测试
# 验真实模型的约束生成（真实高德数据照常打，事实必须是真的）。

import asyncio

from langchain_core.messages import HumanMessage

from app.graph.build import build_graph
from app.graph.state import AgentState
from app.models.brief import PlanningBrief
from tests.eval.audit import audit_plan as _audit_plan  # 独立审计器（不再本文件复制）

CASES = [
    "西安3天带6岁孩子，预算3000，别太累",
    "成都2天吃货路线",
    "杭州周末小众玩法",
    "北京3天历史路线",
    "上海2天亲子游",
    "南京2天带娃，预算2000",
    "重庆3天美食特种兵",
    "武汉2天轻松玩",
    "长沙3天美食之旅",
    "苏州2天园林摄影",
]


def test_facts_consistency_10_cases():
    """10 条真实问句 → 事实一致率 100%（0 违规）。"""
    graph = build_graph()

    async def run_all():
        results = []
        for q in CASES:
            state: AgentState = await graph.ainvoke({
                "messages": [HumanMessage(content=q)],
                "brief": PlanningBrief(), "candidates": [], "plan": None,
                "memory_hits": [], "stage": "new", "errors": [],
                "gather_meta": {}, "sources": [],
                # 人数/预算问过不答 = 用户不想说，按默认值继续（不该阻塞出图）。
                # 本测试验的是事实一致率，不是追问链行为——追问由 test_extras_flow 覆盖。
                "asked_extras": ["party", "budget",
                                 "origin", "intercity", "transport"],
            })
            results.append((q, state))
        return results

    results = asyncio.run(run_all())

    total_problems: list[str] = []
    generated = 0
    for q, state in results:
        plan = state.get("plan")
        if plan is None:
            # 链路明确降级（追问/无候选）不算违规，但必须给出原因
            assert state.get("stage") == "clarify" or state.get("errors"), \
                f"既无 plan 又无解释: {q}"
            continue
        generated += 1
        facts = {p.poi_id: p for p in state["candidates"]}
        problems = _audit_plan(plan, facts)
        for p in problems:
            total_problems.append(f"[{q}] {p}")

    assert generated >= 8, f"10 条 case 只出 {generated} 份行程，链路可用性不足"
    assert not total_problems, \
        f"事实一致率未达 100%（{len(total_problems)} 处违规）:\n" + "\n".join(total_problems[:10])
