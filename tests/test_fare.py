# 交通费估算回归（2026-10-28 新增）：数字是规则估算，不是事实——
# 但估算规则本身要钉死，防止有人改费率口径时悄悄变了语义。
import datetime as dt

from app.models.brief import PlanningBrief
from app.models.plan import Block, DayPlan, TravelLeg, TripPlan
from app.services.fare import estimate_leg_fare, plan_transport_cost


def test_walk_free():
    assert estimate_leg_fare(TravelLeg(mode="walk", minutes=30, distance_m=2000)) == 0.0


def test_transit_flat_fare():
    assert estimate_leg_fare(TravelLeg(mode="transit", minutes=20, distance_m=8000)) == 4.0


def test_drive_within_base_fare():
    # 2km < 起步里程 3km → 只收起步价
    assert estimate_leg_fare(TravelLeg(mode="drive", minutes=10, distance_m=2000)) == 13.0


def test_drive_beyond_base():
    # 10km → 13 + 2.4 × (10 - 3)
    assert estimate_leg_fare(TravelLeg(mode="drive", minutes=25, distance_m=10000)) == 29.8


def test_unknown_distance_counts_zero():
    # 路径服务失败（distance_m=None）不瞎猜
    assert estimate_leg_fare(TravelLeg(mode="drive", minutes=None, distance_m=None)) == 0.0


def _leg(mode, m, d):
    return TravelLeg(mode=mode, minutes=m, distance_m=d)


def test_plan_transport_cost_sums_legs():
    plan = TripPlan(
        brief_snapshot=PlanningBrief(),
        days=[
            DayPlan(blocks=[
                Block(start=dt.time(9, 0), end=dt.time(10, 0), poi_id="a"),
                Block(start=dt.time(10, 30), end=dt.time(11, 30), poi_id="b",
                      travel_from_prev=_leg("transit", 20, 6000)),
            ]),
            DayPlan(blocks=[
                Block(start=dt.time(9, 0), end=dt.time(10, 0), poi_id="c"),
                Block(start=dt.time(10, 30), end=dt.time(11, 30), poi_id="d",
                      travel_from_prev=_leg("drive", 30, 10000)),
            ]),
        ],
    )
    # 4.0 + 29.8
    assert plan_transport_cost(plan) == 33.8


def test_plan_transport_cost_none_without_legs():
    plan = TripPlan(
        brief_snapshot=PlanningBrief(),
        days=[DayPlan(blocks=[Block(start=dt.time(9, 0), end=dt.time(10, 0), poi_id="a")])],
    )
    assert plan_transport_cost(plan) is None
