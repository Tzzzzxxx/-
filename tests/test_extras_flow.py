# 软性三项追问链路（2026-10-30 用户需求：交通方式/出发地通过询问获得）：
# origin → intercity → transport 逐项追问，问过一次不重复，答"默认"走兜底。
# critical（city/days）永远优先，且不记 asked——没答上就一直问。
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


def test_extras_all_asked_routes_to_gather():
    b = PlanningBrief(city="西安", days=3)
    asked = ["origin", "intercity", "transport"]
    assert route_after_extract(_state(b, asked)) == "gather_facts"


def test_extras_answered_routes_to_gather():
    b = PlanningBrief(city="西安", days=3, origin="郑州",
                      intercity="rail", transport="drive")
    assert route_after_extract(_state(b)) == "gather_facts"


def test_partial_extras_ask_next_item():
    b = PlanningBrief(city="西安", days=3, origin="郑州")
    assert route_after_extract(_state(b)) == "ask_missing"


# ---- 追问节点 ----

def test_critical_asked_first_and_not_marked():
    out = ask_missing(_state(PlanningBrief(days=3)))
    assert "哪个城市" in out["messages"][0].content
    assert "asked_extras" not in out  # critical 不记 asked


def test_extras_order_origin_first():
    out = ask_missing(_state(PlanningBrief(city="西安", days=3)))
    assert "从哪个城市出发" in out["messages"][0].content
    assert out["asked_extras"] == ["origin"]


def test_extras_skips_already_asked():
    b = PlanningBrief(city="西安", days=3)
    out = ask_missing(_state(b, ["origin"]))
    assert "高铁" in out["messages"][0].content  # 第二问：intercity
    assert out["asked_extras"] == ["origin", "intercity"]


def test_extras_all_asked_silent_fallback():
    b = PlanningBrief(city="西安", days=3)
    out = ask_missing(_state(b, ["origin", "intercity", "transport"]))
    assert not out.get("messages")  # 不再出问题，路由放行去 gather


def test_transport_question_mentions_city():
    b = PlanningBrief(city="西安", days=3)
    out = ask_missing(_state(b, ["origin", "intercity"]))
    assert "西安" in out["messages"][0].content
