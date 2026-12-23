# 追问链（2026-10-30 需求：交通方式/出发地通过询问获得；2026-11-05 合并追问；
# 2026-11-15 补人数与预算）：按"缺了会不会算错"分三组。
#   ① 城市 / 天数              —— critical，答不上就一直问
#   ② 人数 / 预算              —— 费用的两个乘数，问一次就过
#   ③ 日期 / 出发地 / 交通方式  —— 问一次就过，缺了可降级
#
# 为什么把人数预算提到第 2 组：2026-11-15 之前 Party 永远停在 1 成人、
# budget 永远 None，门票餐饮全按一人算，预算也无从比对。
# 为什么改追问链：用户实测链 A「我想去厦门玩 → 3天 → 下周三 → 高铁500」被拆成
# 四轮，而且 date_start 不可达（模板写了但路由不触发），用户答的"下周三"
# 被当成出发城市。
from datetime import date

from app.graph.nodes import (_waived_pending_slots, ask_missing,
                             route_after_extract)
from app.models.brief import PlanningBrief

# 问出问题 ≠ 问过就不再追问：只有答上/明确放弃才进了结（2026-12-20 修）
def test_partial_money_answer_reasks_only_unanswered():
    """合并问了人数+预算，只答"两个大人" → 下一轮只补问预算，不能默认掉。"""
    b = PlanningBrief(city="西安", days=3, party={"adults": 2, "children": 0})
    st = {"brief": b, "asked_extras": [],
          "ask_attempts": {"party": 1, "budget": 1},
          "pending_asks": ["party", "budget"]}
    assert route_after_extract(st) == "ask_missing"
    out = ask_missing(st)
    text = out["messages"][0].content
    assert "预算" in text and "几个人" not in text
    assert out["pending_asks"] == ["budget"]
    assert out["ask_attempts"] == {"party": 1, "budget": 2}


def test_partial_trip_answer_reasks_only_origin():
    """答了"明天"没答出发地 → 只补问从哪走。"""
    b = PlanningBrief(city="西安", days=3, party={"adults": 2}, budget=3000,
                      date_start=date(2026, 12, 21))
    st = {"brief": b, "asked_extras": [],
          "ask_attempts": {"date_start": 1, "origin": 1}}
    assert route_after_extract(st) == "ask_missing"
    text = ask_missing(st)["messages"][0].content
    assert "从哪个城市走" in text and "哪天出发" not in text


def test_attempts_exhausted_falls_back_to_default():
    """重问用尽仍没答 → 不再缠，按默认值继续。"""
    full = {**_FULL, "budget": None}
    st = {"brief": PlanningBrief(**full), "asked_extras": [],
          "ask_attempts": {"budget": 2}}
    assert route_after_extract(st) == "gather_facts"


def test_waived_slots_settled():
    """答了人数但没答预算、也没说随便 → 预算不能算了结。"""
    b = PlanningBrief(city="西安", days=3, party={"adults": 2, "children": 0})
    assert _waived_pending_slots(["party", "budget"], b, "两个大人") == []
    # 明确说"随便/不知道" → 了结，不再追问
    assert _waived_pending_slots(["party", "budget"], b, "预算随便") == ["budget"]
    # "就我一个人" 抽出来仍是默认 adults=1，要当作已答而不是没答
    b_solo = PlanningBrief(city="西安", days=3)
    assert _waived_pending_slots(["party"], b_solo, "就我一个人") == ["party"]

# 说得够全的 brief：人数、预算、出发地、交通都有（用于验证"不再追问"）
_FULL = dict(city="西安", days=3, party={"adults": 2, "children": 1},
             budget=3000, origin="郑州", intercity="rail", transport="drive")


def _state(brief: PlanningBrief, asked=None) -> dict:
    return {"brief": brief, "asked_extras": asked or []}


# ---- 路由 ----

def test_critical_missing_routes_to_ask():
    assert route_after_extract(_state(PlanningBrief(days=3))) == "ask_missing"


def test_extras_missing_routes_to_ask():
    b = PlanningBrief(city="西安", days=3)
    assert route_after_extract(_state(b)) == "ask_missing"


def test_party_budget_block_even_when_transport_known():
    """交通都说了但人数/预算没说 → 仍要追问（否则费用全按一人算）。"""
    b = PlanningBrief(city="西安", days=3, origin="郑州",
                      intercity="rail", transport="drive")
    assert route_after_extract(_state(b)) == "ask_missing"


def test_date_alone_does_not_block():
    """日期是可选项：其他都齐了就不该为它多开一轮（天气链路支持 None）。"""
    b = PlanningBrief(**_FULL)
    assert route_after_extract(_state(b)) == "gather_facts"


def test_extras_all_asked_routes_to_gather():
    b = PlanningBrief(city="西安", days=3)
    asked = ["party", "budget", "date_start", "origin", "intercity", "transport"]
    assert route_after_extract(_state(b, asked)) == "gather_facts"


def test_extras_answered_routes_to_gather():
    assert route_after_extract(_state(PlanningBrief(**_FULL))) == "gather_facts"


# ---- 追问节点：第 1 组（critical）----

def test_critical_asked_alone_first():
    """城市/天数没答上时只问骨架，不把日期、出发地、人数一起抛出来。"""
    out = ask_missing(_state(PlanningBrief(days=3)))
    text = out["messages"][0].content
    assert "哪个城市" in text
    assert "哪天出发" not in text and "几个人" not in text
    assert out["asked_extras"] == []


def test_critical_not_marked_as_asked():
    """城市/天数没答上就该一直问，不能记进 asked_extras。"""
    out = ask_missing(_state(PlanningBrief()))
    assert "city" not in out["asked_extras"]
    assert "days" not in out["asked_extras"]


# ---- 追问节点：第 2 组（人数 + 预算）----

def test_money_group_asked_before_extras():
    b = PlanningBrief(city="西安", days=3)
    out = ask_missing(_state(b))
    text = out["messages"][0].content
    assert "几个人" in text and "预算" in text
    # 问出 ≠ 了结：未答的不能进 asked_extras，否则用户只答一半就被默认
    assert out["asked_extras"] == []
    assert out["pending_asks"] == ["party", "budget"]


def test_money_group_skipped_when_already_answered():
    """已经说了"2大1小、预算3000"就不该再问。"""
    b = PlanningBrief(city="西安", days=3, party={"adults": 2, "children": 1},
                      budget=3000)
    out = ask_missing(_state(b))
    text = out["messages"][0].content
    assert "几个人" not in text and "预算" not in text


def test_money_group_asked_once_only():
    """问过没答就不再缠（用户可能不想说钱）。"""
    b = PlanningBrief(city="西安", days=3)
    out = ask_missing(_state(b, ["party", "budget"]))
    text = out["messages"][0].content
    assert "几个人" not in text and "预算" not in text


# ---- 追问节点：第 3 组（日期 / 出发地 / 交通）----

def test_trip_extras_after_money_group():
    b = PlanningBrief(city="西安", days=3)
    out = ask_missing(_state(b, ["party", "budget"]))
    text = out["messages"][0].content
    assert "哪天出发" in text and "从哪个城市走" in text
    assert out["asked_extras"] == ["party", "budget"]
    assert out["pending_asks"] == ["date_start", "origin"]


def test_transport_group_last():
    b = PlanningBrief(city="西安", days=3)
    out = ask_missing(_state(b, ["party", "budget", "date_start", "origin"]))
    text = out["messages"][0].content
    assert "高铁" in text and "打车" in text and "西安" in text


def test_all_asked_silent_fallback():
    b = PlanningBrief(city="西安", days=3)
    out = ask_missing(_state(
        b, ["party", "budget", "date_start", "origin", "intercity", "transport"]))
    assert not out.get("messages")  # 不再出问题，路由放行去 gather


def test_extract_brief_settles_waived_slot(monkeypatch):
    """用户答"两个大人，预算随便"：party 抽到、budget 明确放弃 → 只剩 budget 进了结表。"""
    import asyncio

    from langchain_core.messages import HumanMessage

    from app.graph import nodes

    async def fake(system, user):
        return {"party": {"adults": 2}}

    monkeypatch.setattr(nodes, "chat_json", fake)
    st = {"messages": [HumanMessage(content="两个大人，预算随便")],
          "brief": PlanningBrief(city="西安", days=3),
          "pending_asks": ["party", "budget"], "asked_extras": []}
    out = asyncio.run(nodes.extract_brief(st))
    assert out["asked_extras"] == ["budget"]
    assert out["pending_asks"] == []
    # 预算已了结：下一轮追问不再问预算，直接进第三组（日期/出发地）
    nxt = ask_missing({"brief": out["brief"], "asked_extras": out["asked_extras"],
                       "ask_attempts": {"party": 1, "budget": 1}})
    assert "预算" not in nxt["messages"][0].content
    assert "从哪个城市走" in nxt["messages"][0].content
