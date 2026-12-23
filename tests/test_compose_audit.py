# compose 输出审计的补充测试（2026-11-16）：停留时长/路程耗时也是可溯源数字
from datetime import datetime, time

from app.graph.nodes import _sanitize_reasons
from app.models.brief import PlanningBrief
from app.models.facts import Poi
from app.models.plan import Block, DayPlan, TravelLeg, TripPlan

_NOW = datetime(2026, 11, 16, 12, 0, 0)


def _poi(pid, name, category, rating=4.5, price=None):
    return Poi(poi_id=pid, name=name, category=category, raw_typecode="110000",
               location=(108.9, 34.2), rating=rating, price_avg=price,
               fetched_at=_NOW)


FACTS = {
    "M": _poi("M", "珠海博物馆", "museum", rating=4.6),
    "R": _poi("R", "华源餐厅", "restaurant", rating=4.2, price=55.0),
}


def _plan():
    return TripPlan(version=1, brief_snapshot=PlanningBrief(),
                    days=[DayPlan(blocks=[
                        Block(start=time(9, 0), end=time(10, 30), poi_id="M",
                              travel_from_prev=None, reason=""),
                        Block(start=time(10, 50), end=time(11, 50), poi_id="R",
                              travel_from_prev=TravelLeg(mode="drive", minutes=20,
                                                         distance_m=3000),
                              reason=""),
                    ])])


def test_duration_and_travel_numbers_are_allowed():
    """「停留 90 分钟」「路上 20 分钟」都来自行程本身，不该被审计丢掉。"""
    raw = {"M": "室内场馆，停留 90 分钟，雨天也能去",
           "R": "路上 20 分钟，人均 55 元，就近解决午餐"}
    ok = _sanitize_reasons(raw, FACTS, _plan())
    assert "M" in ok and "R" in ok


def test_fabricated_number_still_dropped():
    """票价、星级这些行程里没有的数字，仍然一律丢弃。"""
    raw = {"M": "门票 80 元，4A 级景区，值得一看"}
    assert _sanitize_reasons(raw, FACTS, _plan()) == {}


def test_unknown_poi_id_dropped():
    """模型自创的 poi_id 不接受——理由只回填到行程里真实存在的点。"""
    raw = {"M": "停留 90 分钟，适合室内活动", "NOT_EXIST": "编的"}
    ok = _sanitize_reasons(raw, FACTS, _plan())
    assert set(ok) == {"M"}
