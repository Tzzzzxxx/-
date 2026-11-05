# 追问链（2026-10-30 需求：交通方式/出发地通过询问获得；2026-11-05 改为合并追问）：
# 第 1 组一次问完「城市 / 天数 / 哪天出发 / 从哪走」，第 2 组问「大交通 + 市内交通」。
# 问过一次不重复（记在 asked_extras），critical（city/days）没答上就一直问。
#
# 为什么改：用户实测链 A「我想去厦门玩 → 3天 → 下周三 → 高铁500」被拆成四轮，
# 而且 date_start 不可达（模板写了但路由不触发），用户答的"下周三"被当成出发城市。
from datetime import date

from app.graph.nodes import ask_missing, route_after_extract
from app.models.brief import PlanningBrief


def _state(brief: PlanningBrief, asked=None) -> dict:
    return {"brief": brief, "asked_extras": asked or []}


# ---- 路由 ----

def test_critical_missing_routes_to_ask():
    assert route_after_extract(_state(PlanningBrief(days=3))) == "ask_missing"


def test_extras_missing_routes_to_ask():
    b = PlanningBrief(city="西安", days=3)
    assert route_after_extract(_state(b)) == "ask_missing"


def test_date_alone_does_not_block():
    """日期是可选项：其他都齐了就不该为它多开一轮（天气链路支持 None）。"""
    b = PlanningBrief(city="西安", days=3, origin="郑州",
                      intercity="rail", transport="drive")
    assert route_after_extract(_state(b)) == "gather_facts"


def test_extras_all_asked_routes_to_gather():
    b = PlanningBrief(city="西安", days=3)
    asked = ["date_start", "origin", "intercity", "transport"]
    assert route_after_extract(_state(b, asked)) == "gather_facts"


def test_extras_answered_routes_to_gather():
    b = PlanningBrief(city="西安", days=3, date_start=date(2026, 11, 10),
                      origin="郑州", intercity="rail", transport="drive")
    assert route_after_extract(_state(b)) == "gather_facts"


# ---- 追问节点：第 1 组 ----

def test_trip_group_asked_in_one_message():
    """城市/日期/出发地合并成一句，不再一轮一个。"""
    out = ask_missing(_state(PlanningBrief(days=3)))
    text = out["messages"][0].content
    assert "哪个城市" in text
    assert "哪天出发" in text and "从哪个城市走" in text
    assert out["asked_extras"] == ["date_start", "origin"]


def test_critical_not_marked_as_asked():
    """城市/天数没答上就该一直问，不能记进 asked_extras。"""
    out = ask_missing(_state(PlanningBrief()))
    assert "city" not in out["asked_extras"]
    assert "days" not in out["asked_extras"]


# ---- 追问节点：第 2 组 ----

def test_transport_group_after_trip_group():
    b = PlanningBrief(city="西安", days=3)
    out = ask_missing(_state(b, ["date_start", "origin"]))
    text = out["messages"][0].content
    assert "高铁" in text and "打车" in text and "西安" in text
    assert out["asked_extras"] == ["date_start", "origin",
                                   "intercity", "transport"]


def test_all_asked_silent_fallback():
    b = PlanningBrief(city="西安", days=3)
    out = ask_missing(_state(b, ["date_start", "origin",
                                 "intercity", "transport"]))
    assert not out.get("messages")  # 不再出问题，路由放行去 gather
