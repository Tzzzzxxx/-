"""意图评测矩阵（阶段0，2026-10-30）。

设计：classify_intent 的决策链是 寒暄正则 → 介绍守卫 → LLM 分类 → 启发式兜底。
本文件把 LLM 全程 mock 成挂掉，强制走确定性层——这样离线测试验证的是
"就算 deepseek 挂了/答错，哪些 case 仍然必须答对"。改任何路由正则之前
先跑这里；KNOWN_GAPS 是反转断言（钉住已知 hole），修复后翻红提醒挪进 CASES。
真实 LLM 层的准确率用 tests/eval/run_intent_eval.py 手动评测。
"""
import pytest
from langchain_core.messages import HumanMessage

import app.graph.nodes as nodes
from app.graph.nodes import PlanningBrief, classify_intent
from app.llm import LLMError

from tests.intent_cases import CASES, KNOWN_GAPS


def _state(text: str, has_plan: bool) -> dict:
    return {"messages": [HumanMessage(content=text)],
            "plan": object() if has_plan else None,
            "brief": PlanningBrief()}


@pytest.fixture
def llm_down(monkeypatch):
    """LLM 必挂：任何调用抛 LLMError。守卫/寒暄层不该调它，
    调了就说明确定性层失效，case 走到兜底后自然判错暴露问题。"""
    async def boom(system, user):
        raise LLMError("eval: llm down")

    monkeypatch.setattr(nodes, "chat_json", boom)


@pytest.mark.anyio
@pytest.mark.parametrize("case", [c for c in CASES if c[3] == "chitchat"],
                         ids=lambda c: c[0][:24])
async def test_chitchat_layer(llm_down, case):
    text, expected, has_plan, _d, _n = case
    out = await classify_intent(_state(text, has_plan))
    assert out["intent"] == expected


@pytest.mark.anyio
@pytest.mark.parametrize("case", [c for c in CASES if c[3] == "guard"],
                         ids=lambda c: c[0][:24])
async def test_guard_layer(llm_down, case):
    text, expected, has_plan, _d, _n = case
    out = await classify_intent(_state(text, has_plan))
    assert out["intent"] == expected


@pytest.mark.anyio
@pytest.mark.parametrize("case", [c for c in CASES if c[3] == "fallback"],
                         ids=lambda c: c[0][:24])
async def test_fallback_layer(llm_down, case):
    text, expected, has_plan, _d, _n = case
    out = await classify_intent(_state(text, has_plan))
    assert out["intent"] == expected


@pytest.mark.anyio
@pytest.mark.parametrize("case", KNOWN_GAPS, ids=lambda c: c[0][:24])
async def test_known_gaps_still_broken(llm_down, case):
    """反转断言：KNOWN_GAPS 里的 case 现在应该仍是错的。
    哪天这条翻红 = hole 已被修好 → 把 case 挪进 CASES 并从 KNOWN_GAPS 删除。"""
    text, expected, has_plan, actual, _reason = case
    out = await classify_intent(_state(text, has_plan))
    assert out["intent"] == actual, (
        f"「{text}」的行为变了：现在是 {out['intent']}，钉住的 hole 是 {actual}。"
        f"如果它已被修成 {expected}，请把该 case 从 KNOWN_GAPS 挪进 CASES")


def test_dataset_covers_all_intents():
    """评测集本身要覆盖全部五类意图，防止'标尺'缺角。"""
    covered = {e for _t, e, _hp, _d, _n in CASES}
    assert covered == {"chitchat", "search_ask", "ask", "modify", "new_trip"}


def test_dataset_covers_real_incidents():
    """这几天真实翻车的 case 必须在册（教训账本不许删）。"""
    texts = " ".join(t for t, *_ in CASES)
    assert "详细介绍下鼓浪屿" in texts        # 10-30 介绍翻车
    assert "你搞错了" in texts                # 10-30 方向翻车
    assert "每一个地点" in texts              # 10-30 explain 起源 case
