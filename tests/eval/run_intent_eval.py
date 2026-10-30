"""意图层真实 LLM 评测（阶段0，手动跑，不进 pytest/CI）。

用法（项目根目录）：
    venv\\Scripts\\python -m tests.eval.run_intent_eval

跑 CASES + LLM_CASES 全部样本过真实分类器（.env 的 deepseek），输出：
- 总准确率 / 分意图准确率
- 混淆矩阵（行=期望，列=实际，看哪两类互相混）
- 判错的 case 明细（新翻车的进 KNOWN_GAPS）

成本：约 60 条样本 × 1 次 LLM 调用，deepseek 一次几分钱。
确定性层（寒暄正则/守卫）不调 LLM 直接短路，所以只有 LLM_CASES 和
兜底层接不住的 case 真正花钱。
"""
from __future__ import annotations

import asyncio
from collections import Counter

from langchain_core.messages import HumanMessage

from app.graph.nodes import PlanningBrief, classify_intent
from tests.intent_cases import CASES, LLM_CASES

INTENTS = ("chitchat", "search_ask", "ask", "modify", "new_trip")


def _state(text: str, has_plan: bool) -> dict:
    return {"messages": [HumanMessage(content=text)],
            "plan": object() if has_plan else None,
            "brief": PlanningBrief()}


async def main() -> None:
    samples = [(t, e, hp, note) for t, e, hp, _d, note in CASES]
    samples += [(t, e, hp, note) for t, e, hp, note in LLM_CASES]

    confusion: dict[str, Counter] = {i: Counter() for i in INTENTS}
    errors: list[str] = []
    n = 0
    for text, expected, has_plan, note in samples:
        try:
            out = await classify_intent(_state(text, has_plan))
            actual = out.get("intent")
        except Exception as e:  # noqa: BLE001 — 单条失败不断评测
            actual = f"<error: {e}>"
        n += 1
        mark = "OK " if actual == expected else "MISS"
        print(f"[{mark}] {expected:<10} -> {str(actual):<12} | {text[:36]}  ({note})")
        if expected in confusion:
            confusion[expected][str(actual)] += 1
            if actual != expected:
                errors.append(f"「{text}」 期望 {expected} 实得 {actual} —— {note}")

    total = len(samples)
    print("\n===== 分意图准确率 =====")
    for intent in INTENTS:
        cnt = confusion[intent]
        tot = sum(cnt.values())
        if not tot:
            continue
        print(f"{intent:<10} {cnt[intent]}/{tot}")
    acc = (total - len(errors)) / total if total else 0
    print(f"\n总准确率: {total - len(errors)}/{total} = {acc:.0%}")
    print("\n===== 混淆矩阵（行=期望，列=实际）=====")
    header = "        " + "".join(f"{i[:7]:>9}" for i in INTENTS) + "     其他"
    print(header)
    for row in INTENTS:
        cells = "".join(f"{confusion[row][c]:>9}" for c in INTENTS)
        other = sum(v for k, v in confusion[row].items() if k not in INTENTS)
        print(f"{row:<8}{cells}{other:>6}")
    if errors:
        print("\n===== 判错明细（新的进 KNOWN_GAPS）=====")
        for e in errors:
            print(" -", e)


if __name__ == "__main__":
    asyncio.run(main())
