"""方向守卫 / 追问槽位 / 重规划路由 回归测试。
背景（2026-10-30 用户实测）：三连 bug——
①答"从哪个城市出发？"→"深圳"，把已确认的目的地拉萨覆盖成了深圳；
②"我是从深圳出发去拉萨，你搞错了"落在增量修改分支被回"没听懂"；
③追问大交通时用户说"帮我查需要多少钱"，被无声忽略。"""
from langchain_core.messages import AIMessage, HumanMessage

from app.graph.nodes import (
    PlanningBrief,
    _apply_direction_guard,
    _audit_text,
    _looks_like_question,
    _looks_like_replan,
    _numbers_in_facts,
    _poi_list_text,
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


def test_origin_walk_phrase_never_overwrites_city():
    """2026-12-20 实测：「从广州走」被抽成 city=广州，覆盖了已确认的深圳，
    下一轮追问变成"到广州坐高铁…"。方向守卫必须认"从X走"。"""
    patch = _patch(city="广州")
    _apply_direction_guard(patch, "从广州走")
    assert patch.origin == "广州"
    assert patch.city is None
    # 没被当成城市名的普通短语别乱抽
    p2 = _patch()
    _apply_direction_guard(p2, "从这里走")
    assert p2.origin is None


def test_extract_brief_from_guangzhou_walk_keeps_shenzhen(monkeypatch):
    """端到端抽取：已有 brief.city=深圳，用户答「从广州走」，目的地不能被覆盖。"""
    import asyncio

    from app.graph import nodes

    async def fake(system, user):
        # 模拟真实 LLM 把出发地同时塞进 city 和 origin
        return {"city": "广州", "origin": "广州"}

    monkeypatch.setattr(nodes, "chat_json", fake)
    st = {"messages": [HumanMessage(content="从广州走")],
          "brief": PlanningBrief(city="深圳", days=3)}
    out = asyncio.run(nodes.extract_brief(st))
    assert out["brief"].city == "深圳"
    assert out["brief"].origin == "广州"


def test_pending_origin_question_slots_to_origin():
    """用户在回答"从哪个城市出发?"时只回一个城市名 → 填 origin，不动 city。"""
    msgs = [HumanMessage(content="我想去拉萨玩3天"),
            AIMessage(content="从哪个城市出发?"),
            HumanMessage(content="深圳")]
    patch = _patch(city="深圳")
    _slot_pending_answer(patch, "深圳", msgs)
    assert patch.origin == "深圳"
    assert patch.city is None


def test_date_answer_not_slotted_as_origin():
    """问「从哪个城市走」，答「下周三」——日期不能填成出发地。
    2026-11-05 实测链 A：这条错位导致整条追问链往下全错（从没问过日期，
    出发地却变成了"下周三"）。"""
    msgs = [HumanMessage(content="我想去厦门玩"),
            AIMessage(content="玩几天、哪天出发、从哪个城市走？"),
            HumanMessage(content="下周三")]
    patch = _patch(city="下周三")          # 模型把日期误抽成城市
    patch.origin = "下周三"
    _slot_pending_answer(patch, "下周三", msgs)
    assert patch.city is None and patch.origin is None
    # 目的地不会被搬成出发地（厦门是 brief 里已有的，patch 里没有）
    patch2 = _patch()
    _slot_pending_answer(patch2, "下周三", msgs)
    assert patch2.origin is None and patch2.city is None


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


# ---------- 2026-11-05：回答质量（逐句审计 + 人话兜底） ----------

def test_audit_normalizes_number_format():
    """08:30 和 8:30 是同一个事实。原先按字符串比对，格式差异被判成编造，
    整段介绍被废——这是"介绍变列表"的主因之一。"""
    view = '{"hours":"周一至周日 08:30-17:30","rating":4.9,"price_avg":60.0}'
    assert _numbers_in_facts("开放时间8:30-17:30", view)
    assert _numbers_in_facts("评分4.90，人均60", view)
    # 真编造的数字仍然拦得住
    assert not _numbers_in_facts("始建于1903年", view)


def test_audit_drops_only_bad_sentence():
    """逐句裁剪：删掉含不可溯源数字的句子，保留有信息量的介绍句。
    整段否决会让回答退化成"鼓浪屿（4.9分）；皓月园（4.7分）"这种抄表。"""
    view = '{"name":"鼓浪屿风景名胜区","rating":4.9}'
    text = ("鼓浪屿是厦门岛西南侧的一座小岛，岛上不通汽车，适合步行。"
            "它始建于1903年。评分4.9，适合慢慢逛。")
    kept, dropped = _audit_text(text, view)
    assert dropped == 1
    assert "适合步行" in kept and "评分4.9" in kept
    assert "1903" not in kept


def test_template_intro_is_conversational():
    """兜底也不该念时间表：要带时段 + 推荐理由，且时间不带秒。"""
    from datetime import date as _d, datetime as _dt
    from app.models.facts import Poi
    from app.models.plan import Block, DayPlan, TripPlan

    poi = Poi(poi_id="p1", name="八廓街", category="district", rating=4.6,
              location=(91.13, 29.65), raw_typecode="景点",
              fetched_at=_dt(2026, 11, 1, 9, 0))
    plan = TripPlan(
        version=1, brief_snapshot=PlanningBrief(city="拉萨", days=1),
        days=[DayPlan(date=_d(2026, 11, 1), weather=None,
                      blocks=[Block(poi_id="p1", start="09:00", end="10:30",
                                    reason="4.6分，转经道就在旁边")])],
        alternates=[], sources=[],
    )
    intro = _template_intro(plan, {"p1": poi})
    assert "上午八廓街" in intro and "转经道就在旁边" in intro
    assert "09:00:00" not in intro


def test_poi_list_fallback_has_more_than_score():
    """search_reply 兜底：除评分外补类型/地址，至少能当决策依据。"""
    from datetime import datetime as _dt
    from app.models.facts import Poi

    p = Poi(poi_id="p1", name="鼓浪屿风景名胜区", category="景点", rating=4.9,
            address="思明区鼓浪屿街道", location=(118.06, 24.44),
            raw_typecode="风景名胜", fetched_at=_dt(2026, 11, 1, 9, 0))
    text = _poi_list_text("厦门", [p])
    assert "鼓浪屿风景名胜区" in text and "4.9分" in text
    assert "思明区鼓浪屿街道" in text
    assert "想细讲哪一个" in text


# ---------- 2026-12-20：答"明天"后不重问日期 / 答"广州"不覆盖深圳 ----------

def test_bare_city_answer_moves_even_if_llm_fills_origin_too():
    """deepseek 有时把"广州"同时填进 city 和 origin，旧逻辑要求
    patch.origin is None 才搬运，结果广州覆盖了深圳。"""
    msgs = [HumanMessage(content="我想去深圳玩3天"),
            AIMessage(content="从哪个城市走？"),
            HumanMessage(content="广州")]
    patch = _patch(city="广州", origin="广州")
    _slot_pending_answer(patch, "广州", msgs)
    assert patch.origin == "广州"
    assert patch.city is None


def test_tomorrow_answer_only_asks_origin_next(monkeypatch):
    """"明天"要抽成具体日期；日期已答后追问只剩"从哪个城市走？"。"""
    import asyncio
    from datetime import date, timedelta

    from app.graph import nodes

    async def fake(system, user):
        return {}  # 模拟 LLM 没把"明天"换算成日期

    monkeypatch.setattr(nodes, "chat_json", fake)
    st = {"messages": [HumanMessage(content="我想去深圳玩3天"),
                       AIMessage(content="哪天出发、从哪个城市走？"),
                       HumanMessage(content="明天")],
          "brief": PlanningBrief(city="深圳", days=3,
                                 party={"adults": 2}, budget=5000)}
    out = asyncio.run(nodes.extract_brief(st))
    assert out["brief"].date_start == date.today() + timedelta(days=1)
    nxt = nodes.ask_missing({"brief": out["brief"], "asked_extras": [],
                             "ask_attempts": {"date_start": 1, "origin": 1}})
    text = nxt["messages"][0].content
    assert text == "从哪个城市走？"


def test_answer_guangzhou_keeps_shenzhen_then_asks_shenzhen(monkeypatch):
    """整段复现截图：明天 → 广州，目的地仍是深圳，追问"到深圳…"。"""
    import asyncio

    from app.graph import nodes

    async def fake(system, user):
        return {"city": "广州", "origin": "广州"}

    monkeypatch.setattr(nodes, "chat_json", fake)
    brief = PlanningBrief(city="深圳", days=3, party={"adults": 2}, budget=5000,
                          date_start=__import__("datetime").date(2026, 12, 21))
    st = {"messages": [HumanMessage(content="我想去深圳玩3天"),
                       AIMessage(content="哪天出发、从哪个城市走？"),
                       HumanMessage(content="明天"),
                       AIMessage(content="从哪个城市走？"),
                       HumanMessage(content="广州")],
          "brief": brief}
    out = asyncio.run(nodes.extract_brief(st))
    assert out["brief"].city == "深圳"
    assert out["brief"].origin == "广州"
    nxt = nodes.ask_missing({"brief": out["brief"], "asked_extras": [],
                             "ask_attempts": {"date_start": 1, "origin": 1}})
    text = nxt["messages"][0].content
    assert "到深圳坐高铁" in text and "广州" not in text
