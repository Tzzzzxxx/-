# M1-4 验收：硬过滤剔除 avoid/超距离/闭馆项；亲子时博物馆>酒吧；雨天 indoor 上升；同输入结果一致
# 全离线：POI 用测试工厂造，不碰网络

from datetime import datetime, time

from app.models.brief import PlanningBrief
from app.models.facts import Poi, Weather
from app.services.ranker import rank

CENTER = (108.943, 34.261)  # 钟楼，当锚点


def make_poi(poi_id, name, category, rating=4.5, price_avg=None, indoor=None,
             open_hours=None, location=(108.95, 34.27)) -> Poi:
    return Poi(
        poi_id=poi_id, name=name, category=category, raw_typecode="000000",
        location=location, rating=rating, price_avg=price_avg, open_hours=open_hours,
        address="", indoor=indoor, fetched_at=datetime(2026, 10, 28, 12, 0),
    )


def make_pois() -> list[Poi]:
    """固定 POI 列表：2 博物馆 + 1 公园 + 1 酒吧 + 1 远郊 + 1 早早关门 + 1 天价。"""
    return [
        make_poi("M1", "陕西历史博物馆", "museum", rating=4.8, indoor=True,
                 open_hours="周一至周日 09:00-18:00"),
        make_poi("M2", "西安碑林博物馆", "museum", rating=4.6, indoor=True,
                 open_hours="08:00-18:00"),
        make_poi("P1", "兴庆宫公园", "park", rating=4.4, indoor=False),
        make_poi("B1", "某Livehouse酒吧", "other", rating=4.7),
        make_poi("F1", "远离市区的某山庄", "viewpoint", rating=4.9,
                 location=(109.9, 34.9)),                      # >30km
        make_poi("C1", "凌晨关门的老茶楼", "other", rating=4.3,
                 open_hours="05:00-08:00"),                    # 与 9-21 窗口不重叠
        make_poi("$1", "天价私房菜", "restaurant", rating=4.9, price_avg=800.0),
    ]


BRIEF = PlanningBrief(city="西安", days=1, budget=3000.0)

RAIN = Weather(date=datetime(2026, 10, 28).date(), day_weather="中雨",
               night_weather="小雨", day_temp=15, night_temp=10)
SUNNY = Weather(date=datetime(2026, 10, 28).date(), day_weather="晴",
                night_weather="晴", day_temp=22, night_temp=12)


class TestHardFilter:
    def test_avoid_by_category(self):
        r = rank(make_pois(), PlanningBrief(city="西安", avoid=["博物馆"]))
        ids = [p.poi_id for p in r.ranked]
        alt_ids = [p.poi_id for p, _ in r.alternates]
        assert "M1" not in ids and "M2" not in ids
        assert {"M1", "M2"} <= set(alt_ids)

    def test_avoid_by_name_keyword(self):
        r = rank(make_pois(), PlanningBrief(city="西安", avoid=["酒吧"]))
        assert all("酒吧" not in p.name for p in r.ranked)

    def test_distance_over_30km(self):
        r = rank(make_pois(), BRIEF, anchor=CENTER)
        ids = [p.poi_id for p in r.ranked]
        reasons = dict((p.poi_id, why) for p, why in r.alternates)
        assert "F1" not in ids
        assert "30km" in reasons["F1"]

    def test_closed_before_window(self):
        """营业 05:00-08:00，计划窗 09:00-21:00，完全不重叠 → 剔除。"""
        r = rank(make_pois(), BRIEF)
        assert all(p.poi_id != "C1" for p in r.ranked)

    def test_unverified_open_hours_not_filtered(self):
        """营业时间解析不了（None）→ 不剔除，按设计文档 §12 标 unverified。"""
        r = rank([make_poi("U1", "营业时间未知小店", "street", open_hours=None)],
                 BRIEF)
        assert [p.poi_id for p in r.ranked] == ["U1"]

    def test_budget_static_filter(self):
        """预算充足时天价餐厅保留；预算收紧（日均500）时被静态拦截。"""
        r = rank(make_pois(), BRIEF)  # 日均 3000，人均 800 不超 → 保留
        assert any(p.poi_id == "$1" for p in r.ranked)
        r2 = rank(make_pois(), PlanningBrief(city="西安", days=1, budget=500.0))
        assert all(p.poi_id != "$1" for p in r2.ranked)
        assert any("预算" in why for _, why in r2.alternates)

    def test_alternates_have_reasons(self):
        r = rank(make_pois(), BRIEF, anchor=CENTER)
        assert r.alternates, "应有落选项"
        assert all(why for _, why in r.alternates), "每条落选都要有可归因原因"


class TestScoring:
    def test_family_interest_museum_beats_bar(self):
        brief = PlanningBrief(city="西安", interests=["亲子"])
        r = rank(make_pois(), brief)
        ids = [p.poi_id for p in r.ranked]
        assert ids.index("M1") < ids.index("B1")

    def test_rain_boosts_indoor(self):
        """同一批候选，雨天时 indoor=True 的 POI 相对位次应上升。"""
        base = [make_poi("I1", "室内科技馆", "museum", rating=4.3, indoor=True),
                make_poi("O1", "郊野大公园", "park", rating=4.5, indoor=False)]
        sunny_order = [p.poi_id for p in rank(base, BRIEF, weather=SUNNY).ranked]
        rain_order = [p.poi_id for p in rank(base, BRIEF, weather=RAIN).ranked]
        assert sunny_order == ["O1", "I1"]   # 晴天：评分高的公园先
        assert rain_order == ["I1", "O1"]    # 雨天：室内反超

    def test_novelty_avoids_all_museums(self):
        """头部连续放博物馆后，novelty 会压低下一个博物馆的相对优势。"""
        r = rank(make_pois(), PlanningBrief(city="西安", interests=["历史"]))
        cats = [p.category for p in r.ranked[:3]]
        assert len(set(cats)) >= 2, "前 3 名不应全是同一类目"

    def test_reproducible(self):
        """同一输入两次运行，结果序列完全一致（规则引擎的立身之本）。"""
        a = [p.poi_id for p in rank(make_pois(), BRIEF, anchor=CENTER).ranked]
        b = [p.poi_id for p in rank(make_pois(), BRIEF, anchor=CENTER).ranked]
        assert a == b
