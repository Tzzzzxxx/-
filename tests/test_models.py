# 三层数据模型测试（M1-2 验收）
# 重点：rating=None 不被填 0；merge 只覆盖非 None；TripPlan 序列化往返一致

from datetime import date, datetime, time

import pytest
from pydantic import ValidationError

from app.models.brief import Party, PlanningBrief
from app.models.facts import Poi, Weather
from app.models.plan import AlternateItem, Block, DayPlan, TravelLeg, TripPlan


def _make_poi(**overrides) -> Poi:
    """测试工厂：一份合法 POI，单测按需覆盖个别字段。"""
    base = dict(
        poi_id="B000A8UIN8",
        name="秦始皇兵马俑博物馆",
        category="museum",
        raw_typecode="110101",
        location=(109.2785, 34.3845),
        rating=4.8,
        price_avg=120.0,
        open_hours="08:30-18:00",
        address="西安市临潼区秦陵路",
        indoor=False,
        fetched_at=datetime(2026, 10, 24, 12, 0, 0),
    )
    base.update(overrides)
    return Poi(**base)


class TestFacts:
    def test_rating_none_stays_none(self):
        """验收核心：无评分 → None，绝不能变成 0。"""
        poi = _make_poi(rating=None)
        assert poi.rating is None

    def test_rating_empty_string_coerced_to_none(self):
        """高德 biz_ext.rating 可能返回 ""，模型层归一成 None。"""
        poi = _make_poi(rating="")
        assert poi.rating is None

    def test_rating_zero_coerced_to_none(self):
        """0 分在业务上等于'没有评分'，防御性归一成 None。"""
        poi = _make_poi(rating=0)
        assert poi.rating is None

    def test_price_avg_none_allowed(self):
        poi = _make_poi(price_avg=None)
        assert poi.price_avg is None

    def test_location_from_amap_string(self):
        """高德 location="lng,lat" 字符串自动解析，顺序必须是 (lng, lat)。"""
        poi = _make_poi(location="109.2785,34.3845")
        assert poi.location == (109.2785, 34.3845)
        assert poi.location[0] > poi.location[1]  # 西安：lng > lat

    def test_location_bad_string_rejected(self):
        with pytest.raises(ValidationError):
            _make_poi(location="109.2785")

    def test_weather_is_rainy(self):
        rain = Weather(date=date(2026, 10, 25), day_weather="小雨",
                       night_weather="阴", day_temp=18, night_temp=10)
        sunny = Weather(date=date(2026, 10, 25), day_weather="晴",
                        night_weather="晴", day_temp=22, night_temp=12)
        assert rain.is_rainy
        assert not sunny.is_rainy


class TestBriefMerge:
    def test_merge_only_overrides_non_none(self):
        """验收核心：merge 不做 dict.update，None 不会盖掉已有值。"""
        brief = PlanningBrief(city="西安", days=3)
        patch = PlanningBrief(budget=3000.0)  # 只说了预算
        brief.merge(patch)
        assert brief.city == "西安"      # 未提及 → 保留
        assert brief.days == 3           # 未提及 → 保留
        assert brief.budget == 3000.0    # 明确说了 → 覆盖

    def test_merge_overrides_changed_value(self):
        """用户第二次说'改成 4 天'，days 被覆盖。"""
        brief = PlanningBrief(city="西安", days=3)
        brief.merge(PlanningBrief(days=4))
        assert brief.days == 4

    def test_merge_empty_list_does_not_wipe(self):
        """空列表视为'未提及'：第二句话没提 interests，不能清掉第一句的亲子。"""
        brief = PlanningBrief(city="西安", interests=["亲子"])
        brief.merge(PlanningBrief(days=2, interests=[]))
        assert brief.interests == ["亲子"]

    def test_merge_default_party_does_not_wipe(self):
        """other 的默认 Party（1成人0小孩）不能盖掉已知的带娃信息。"""
        brief = PlanningBrief(city="西安", party=Party(adults=2, children=1, child_ages=[6]))
        brief.merge(PlanningBrief(days=2))
        assert brief.party.children == 1
        assert brief.party.child_ages == [6]

    def test_missing_critical_priority(self):
        assert PlanningBrief().missing_critical() == ["city"]
        assert PlanningBrief(city="西安").missing_critical() == ["days"]
        # date_start 不阻塞：天气链路支持 weather=None，没日期照样出行程（M1-6 决策）
        assert PlanningBrief(city="西安", days=3).missing_critical() == []
        assert PlanningBrief(city="西安", days=3,
                             date_start=date(2026, 11, 1)).missing_critical() == []


class TestTripPlan:
    def _make_plan(self) -> TripPlan:
        poi = _make_poi()
        return TripPlan(
            brief_snapshot=PlanningBrief(city="西安", days=1),
            days=[DayPlan(
                date=date(2026, 11, 1),
                blocks=[Block(
                    start=time(9, 0), end=time(11, 0),
                    poi_id=poi.poi_id,
                    travel_from_prev=TravelLeg(mode="drive", minutes=40, distance_m=35000),
                    reason="4.8 分博物馆，亲子首选",
                )],
            )],
            alternates=[AlternateItem(poi_id="B0FFG0ABC", reason="距已选点 35km，跨区")],
            estimated_cost=120.0,
        )

    def test_serialization_roundtrip(self):
        """验收核心：dump 成 JSON 再 validate 回来，字段完全一致。
        这是 MCP/API 传输（JSON 没有元组和 time 类型）必须成立的结构保证。"""
        plan = self._make_plan()
        restored = TripPlan.model_validate(plan.model_dump(mode="json"))
        assert restored == plan

    def test_block_has_no_display_fields(self):
        """铁律的结构性证明：Block 的字段清单里不允许出现 name/rating/price。"""
        fields = set(Block.model_fields)
        assert "name" not in fields
        assert "rating" not in fields
        assert "price_avg" not in fields
        assert "poi_id" in fields
