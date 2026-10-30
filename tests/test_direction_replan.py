"""方向守卫 / 追问槽位 / 重规划路由 回归测试。
背景（2026-10-30 用户实测）：三连 bug——
①答"从哪个城市出发？"→"深圳"，把已确认的目的地拉萨覆盖成了深圳；
②"我是从深圳出发去拉萨，你搞错了"落在增量修改分支被回"没听懂"；
③追问大交通时用户说"帮我查需要多少钱"，被无声忽略。"""
from langchain_core.messages import AIMessage, HumanMessage

from app.graph.nodes import (
    PlanningBrief,
    _apply_direction_guard,
    _looks_like_question,
    _looks_like_replan,
    _numbers_in_facts,
    _slot_pending_answer,
    _template_intro,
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


def test_question_detection():
    """咨询/讲解类问题走 explain 通道（2026-10-30 实测被回"没听懂"）。"""
    assert _looks_like_question("帮我介绍一下计划里的每一个地点")
    assert _looks_like_question("为什么选布达拉宫")
    assert _looks_like_question("西藏自然科学博物馆好玩吗")
    # 修改指令不是咨询
    assert not _looks_like_question("第二天去掉兵马俑")
    assert not _looks_like_question("预算改成2000")


def test_number_audit():
    """intro 里的数字必须都在行程 JSON 里出现过，编造即拒绝。"""
    view = '{"blocks":[{"name":"西藏博物馆","rating":4.4,"time":"11:30-13:50"}],"estimated_cost":269}'
    assert _numbers_in_facts("西藏博物馆评分4.4，总花费约269元", view)
    assert not _numbers_in_facts("博物馆海拔3650米", view)


def test_structural_numbers_pass_audit():
    """「第1天」的 1 / 「10个安排」的 10 必须能过审计——2026-10-30 实锤：
    view 不含结构数字导致 explain 从未走过 LLM，全程模板兜底。"""
    view = '{"n_days":3,"n_blocks":10,"days":[{"day":1,"n_blocks":2,"blocks":[]}]}'
    assert _numbers_in_facts("第1天安排了2个地点，3天共10个安排", view)


def test_template_intro_lists_day_names():
    """讲解兜底：按天列地点名，只拼事实。"""
    from datetime import date as _d, datetime as _dt
    from app.models.facts import Poi
    from app.models.plan import Block, DayPlan, TripPlan

    poi = Poi(poi_id="p1", name="八廓街", category="district",
              location=(91.13, 29.65), raw_typecode="景点",
              fetched_at=_dt(2026, 11, 1, 9, 0))
    plan = TripPlan(
        version=1,
        brief_snapshot=PlanningBrief(city="拉萨", days=1),
        days=[DayPlan(date=_d(2026, 11, 1), weather=None,
                      blocks=[Block(poi_id="p1", start="09:00", end="10:30")])],
        alternates=[], sources=[],
    )
    intro = _template_intro(plan, {"p1": poi})
    assert "第1天" in intro and "八廓街" in intro
