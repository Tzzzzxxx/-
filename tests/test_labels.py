# M2-3 卡片状态标签 + 天气适配集成测试（全离线）

import asyncio
import datetime as dt
from datetime import date

from app.models.facts import Poi, Weather
from app.services.labels import block_labels, plan_labels
from app.services.scheduler import schedule_day

_NOW = dt.datetime(2026, 10, 28, 12, 0, 0)


def make_poi(pid, name, category, indoor):
    return Poi(poi_id=pid, name=name, category=category, raw_typecode="110000",
               location=(108.9, 34.2), indoor=indoor, fetched_at=_NOW)


def make_weather(day_weather: str) -> Weather:
    return Weather(date=date(2026, 11, 1), day_weather=day_weather,
                   night_weather="晴", day_temp=20, night_temp=10)


T = dt.time


class TestBlockLabels:
    def test_reservation_categories(self):
        assert "需预约" in block_labels(make_poi("A", "博物馆", "museum", True), None, T(9, 0), T(11, 0))
        assert "需预约" in block_labels(make_poi("B", "大雁塔", "temple", None), None, T(9, 0), T(11, 0))
        assert "需预约" not in block_labels(make_poi("C", "公园", "park", False), None, T(9, 0), T(11, 0))

    def test_rain_backup_only_indoor_on_rainy_day(self):
        rain = make_weather("小雨")
        sunny = make_weather("晴")
        indoor = make_poi("A", "博物馆", "museum", True)
        outdoor = make_poi("C", "公园", "park", False)
        unknown = make_poi("D", "商店", "other", None)
        assert "雨天备选" in block_labels(indoor, rain, T(9, 0), T(11, 0))
        assert "雨天备选" not in block_labels(outdoor, rain, T(9, 0), T(11, 0))
        assert "雨天备选" not in block_labels(unknown, rain, T(9, 0), T(11, 0)), \
            "indoor 未知时不许贴雨天标签——宁缺勿假"
        assert "雨天备选" not in block_labels(indoor, sunny, T(9, 0), T(11, 0))
        assert "雨天备选" not in block_labels(indoor, None, T(9, 0), T(11, 0))

    def test_night_label(self):
        poi = make_poi("A", "步行街", "street", False)
        assert "夜间" in block_labels(poi, None, T(17, 30), T(19, 0))
        assert "夜间" in block_labels(poi, None, T(9, 0), T(18, 31))
        assert "夜间" not in block_labels(poi, None, T(9, 0), T(18, 30))
        assert "夜间" not in block_labels(poi, None, T(9, 0), T(11, 0))

    def test_label_order_stable(self):
        poi = make_poi("A", "博物馆", "museum", True)
        rain = make_weather("中雨")
        labels = block_labels(poi, rain, T(17, 30), T(19, 0))
        assert labels == ["需预约", "雨天备选", "夜间"]


class TestPlanLabels:
    def test_aggregate_and_order(self):
        from app.models.plan import Block, DayPlan, TripPlan
        from app.models.brief import PlanningBrief

        poi = make_poi("A", "博物馆", "museum", True)
        facts = {"A": poi}
        day = DayPlan(date=None, weather=make_weather("小雨"), blocks=[
            Block(start=T(17, 30), end=T(19, 0), poi_id="A"),
        ])
        plan = TripPlan(version=1, brief_snapshot=PlanningBrief(), days=[day])
        labels = plan_labels(plan, facts)
        assert labels == {"A": ["需预约", "雨天备选", "夜间"]}

    def test_poi_missing_from_facts_skipped(self):
        from app.models.plan import Block, DayPlan, TripPlan
        from app.models.brief import PlanningBrief

        day = DayPlan(date=None, weather=None, blocks=[
            Block(start=T(9, 0), end=T(11, 0), poi_id="X"),
        ])
        plan = TripPlan(version=1, brief_snapshot=PlanningBrief(), days=[day])
        assert plan_labels(plan, {}) == {}


class TestWeatherScheduling:
    """M2-3 验收①：同候选同 brief，雨天室内排位上升（排程级集成）。"""

    async def _first_block(self, day_weather: str) -> str:
        indoor = make_poi("M", "历史博物院", "museum", True)
        outdoor = make_poi("P", "滨河公园", "park", False)
        restaurant = make_poi("R", "老孙家", "restaurant", None)
        # 公园评分更高：晴天理应公园先；雨天室内修正后博物馆反超
        outdoor.rating = 4.8
        indoor.rating = 4.5
        from app.models.brief import PlanningBrief

        brief = PlanningBrief(city="西安", days=1)
        res = await schedule_day(
            [indoor, outdoor, restaurant], brief,
            weather=make_weather(day_weather) if day_weather else None,
            route_fn=fake_route)
        return res.day.blocks[0].poi_id

    def test_rainy_prefers_indoor(self):
        first = asyncio.run(self._first_block("小雨"))
        assert first == "M", "雨天室内博物馆应排第一"

    def test_sunny_prefers_higher_rated_outdoor(self):
        first = asyncio.run(self._first_block("晴"))
        assert first == "P", "晴天没有室内修正，4.8 分公园应排第一"

    def test_no_weather_no_crash(self):
        first = asyncio.run(self._first_block(""))
        assert first in {"M", "P"}


async def fake_route(origin, dest, mode):
    from app.models.plan import TravelLeg
    return TravelLeg(mode=mode, minutes=10, distance_m=1000)
