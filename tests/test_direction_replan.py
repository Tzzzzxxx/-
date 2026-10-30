"""方向守卫 / 追问槽位 / 重规划路由 回归测试。
背景（2026-10-30 用户实测）：三连 bug——
①答"从哪个城市出发？"→"深圳"，把已确认的目的地拉萨覆盖成了深圳；
②"我是从深圳出发去拉萨，你搞错了"落在增量修改分支被回"没听懂"；
③追问大交通时用户说"帮我查需要多少钱"，被无声忽略。"""
from langchain_core.messages import AIMessage, HumanMessage

from app.graph.nodes import (
    PlanningBrief,
    _apply_direction_guard,
    _looks_like_replan,
    _slot_pending_answer,
)


def _patch(**kw) -> PlanningBrief:
    return PlanningBrief(**kw)


def test_origin_phrase_never_overwrites_city():
    """「我从深圳出发」→ origin=深圳；若抽取器把深圳当成了 city，撤销覆盖。"""
    patch = _patch(city="深圳")
    _apply_direction_guard(patch, "我从深圳出发")
    assert patch.origin == "深圳"
    assert patch.city is None


def test_origin_phrase_keeps_real_destination():
    """「从深圳出发去拉萨」→ origin=深圳，city 保持拉萨不被动。"""
    patch = _patch(city="拉萨")
    _apply_direction_guard(patch, "从深圳出发去拉萨，你搞错了")
    assert patch.origin == "深圳"
    assert patch.city == "拉萨"


def test_pending_origin_question_slots_to_origin():
    """用户在回答"从哪个城市出发?"时只回一个城市名 → 填 origin，不动 city。"""
    msgs = [HumanMessage(content="我想去拉萨玩3天"),
            AIMessage(content="从哪个城市出发?"),
            HumanMessage(content="深圳")]
    patch = _patch(city="深圳")
    _slot_pending_answer(patch, "深圳", msgs)
    assert patch.origin == "深圳"
    assert patch.city is None


def test_price_lookup_gets_honest_answer():
    """答大交通问题时问"帮我查多少钱"→ 返回诚实告知文案（没有票价数据源）。"""
    msgs = [AIMessage(content="怎么到拉萨——高铁、飞机还是自驾？"),
            HumanMessage(content="飞机，不算，但是你要帮我查需要多少钱")]
    patch = _patch(intercity="flight")
    note = _slot_pending_answer(patch, "飞机，不算，但是你要帮我查需要多少钱", msgs)
    assert note is not None and "查不了" in note or "不能编" in note


def test_replan_detection():
    assert _looks_like_replan("我是从深圳出发去拉萨，你搞错了")
    assert _looks_like_replan("重新规划，改去成都")
    assert _looks_like_replan("换一个城市吧")
    # 普通修改指令不算重开
    assert not _looks_like_replan("第二天去掉兵马俑")
    assert not _looks_like_replan("把晚餐移到第3天")
