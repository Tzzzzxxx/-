# 住宿层单测：预算倒推、房间数、质心、三态选择。
#
# 重点锁住的不是"选出哪家"，而是**不知道不能当成不可行**：
# 高德对住宿类目根本不返回房价（2026-11-15 实测），所以"无价"是常态。
# 无价时必须照选（档位+距离），不能因为查不到价就当成太贵筛掉。

import asyncio
from datetime import datetime

from app.models.brief import Party
from app.models.facts import Poi
from app.services.lodging import (centroid, fetch_hotels, nightly_cap,
                                  nights_of, pick, rooms_of, tier_of)


def _hotel(pid: str, name: str, price: float | None, lng: float, lat: float,
           type_label: str = "", category: str = "other") -> Poi:
    return Poi(poi_id=pid, name=name, category=category, raw_typecode="100000",
               type_label=type_label,
               location=(lng, lat), price_avg=price, fetched_at=datetime.now())


CENTER = (108.94, 34.34)   # 西安钟楼大致坐标
BUDGET = "住宿服务;宾馆酒店;经济型连锁酒店"
COMFORT = "住宿服务;宾馆酒店;三星级宾馆"
LUXURY = "住宿服务;宾馆酒店;五星级宾馆"


def test_nights_and_rooms():
    assert nights_of(1) == 0      # 一天往返不住
    assert nights_of(3) == 2
    assert rooms_of(Party(adults=1, children=0)) == 1
    assert rooms_of(Party(adults=2, children=0)) == 1
    assert rooms_of(Party(adults=2, children=1)) == 2   # 3 人开 2 间，不挤标间
    assert rooms_of(Party(adults=4, children=1)) == 3


def test_centroid():
    assert centroid([]) is None
    a = _hotel("a", "A", 100, 108.90, 34.20)
    b = _hotel("b", "B", 100, 109.00, 34.40)
    c = centroid([a, b])
    assert abs(c[0] - 108.95) < 1e-9 and abs(c[1] - 34.30) < 1e-9


def test_nightly_cap_three_states():
    # 没预算 → 不设上限
    assert nightly_cap(budget=None, known_total=800, rooms=2, nights=2) is None
    # 不住 → 不设上限
    assert nightly_cap(budget=3000, known_total=800, rooms=1, nights=0) is None
    # 3000 − 800 = 2200，2 间 × 2 晚 = 4 间夜 → 550
    assert nightly_cap(budget=3000, known_total=800, rooms=2, nights=2) == 550
    # 预算不够 → 负数（不能当成 None 混过去）
    assert nightly_cap(budget=500, known_total=900, rooms=1, nights=2) < 0


def test_tier_of_reads_amap_type():
    assert tier_of(_hotel("a", "甲", None, *CENTER, type_label=BUDGET)) == "budget"
    assert tier_of(_hotel("b", "乙", None, *CENTER, type_label=COMFORT)) == "comfort"
    assert tier_of(_hotel("c", "丙", None, *CENTER, type_label=LUXURY)) == "luxury"
    # 读不出档次就是 unknown，不猜
    assert tier_of(_hotel("d", "丁", None, *CENTER,
                          type_label="住宿服务;住宿服务相关")) == "unknown"


def test_tier_of_falls_back_to_brand():
    """高德 type 常只给"宾馆酒店"（实测大半如此），靠品牌名补档位。"""
    generic = "住宿服务;宾馆酒店;宾馆酒店"
    assert tier_of(_hotel("a", "如家快捷酒店(凤城八路店)", None, *CENTER,
                          type_label=generic)) == "budget"
    assert tier_of(_hotel("b", "西安钟楼永宁门桔子水晶酒店", None, *CENTER,
                          type_label=generic)) == "comfort"
    assert tier_of(_hotel("c", "西安香格里拉大酒店", None, *CENTER,
                          type_label=generic)) == "luxury"
    # type 比品牌权威：平台标了五星，名字里没品牌也按 type 走
    assert tier_of(_hotel("d", "某某酒店", None, *CENTER,
                          type_label="住宿服务;宾馆酒店;五星级宾馆")) == "luxury"


def test_pick_prefers_near_when_price_known():
    near_cheap = _hotel("h1", "近的经济", 300, CENTER[0] + 0.002, CENTER[1], BUDGET)
    far_pricy = _hotel("h2", "远的高档", 480, CENTER[0] + 0.08, CENTER[1], LUXURY)
    far_cheap = _hotel("h3", "远的便宜", 200, CENTER[0] + 0.09, CENTER[1], BUDGET)
    poi, note = pick(center=CENTER, cap=400,
                     hotels=[far_pricy, far_cheap, near_cheap])
    assert poi.poi_id == "h1" and note == ""


def test_pick_all_over_cap_returns_cheapest_with_note():
    a = _hotel("a", "甲", 700, CENTER[0], CENTER[1], LUXURY)
    b = _hotel("b", "乙", 620, CENTER[0] + 0.01, CENTER[1], COMFORT)
    poi, note = pick(center=CENTER, cap=400, hotels=[a, b])
    assert poi.poi_id == "b"
    assert "超上限" in note and "620" in note


def test_pick_no_price_is_not_too_expensive():
    """不知道价格 ≠ 太贵：必须照选，不能因为无价筛光。这是当前的主路径。"""
    a = _hotel("a", "甲", None, CENTER[0], CENTER[1], COMFORT)
    b = _hotel("b", "乙", None, CENTER[0] + 0.01, CENTER[1], COMFORT)
    poi, note = pick(center=CENTER, cap=400, hotels=[a, b])
    assert poi is not None and note == ""
    assert poi.poi_id == "a"      # 距离更近


def test_pick_prefers_tier_matching_budget():
    """无房价时用档位表达"考虑预算"：低预算先看经济型，不先看五星。"""
    near_luxury = _hotel("lux", "近的五星", None, CENTER[0], CENTER[1], LUXURY)
    far_budget = _hotel("bud", "远的经济型", None, CENTER[0] + 0.03, CENTER[1], BUDGET)
    poi, _ = pick(center=CENTER, cap=200, hotels=[near_luxury, far_budget])
    assert poi.poi_id == "bud"

    # 预算宽裕时不再把五星压到后面
    poi2, _ = pick(center=CENTER, cap=1000, hotels=[near_luxury, far_budget])
    assert poi2.poi_id == "lux"


def test_pick_budget_not_enough_returns_none():
    poi, note = pick(center=CENTER, cap=-50,
                     hotels=[_hotel("a", "甲", 300, *CENTER, BUDGET)])
    assert poi is None and "预算不足" in note


def test_pick_empty_pool():
    poi, note = pick(center=CENTER, cap=400, hotels=[])
    assert poi is None and "未检索到酒店" in note


def test_fetch_hotels_search_failure_degrades():
    """住宿是增强项：检索炸了不能拖垮整张行程，返回空池 + 一条说明。"""
    async def boom(*a, **kw):
        raise RuntimeError("network down")

    hotels, note = asyncio.run(fetch_hotels("西安", search_fn=boom))
    assert hotels == [] and "酒店检索失败" in note


def test_fetch_hotels_filters_restaurant():
    async def fake(city, keywords, *, types=None, center=None, radius=0, limit=0):
        return [_hotel("h", "某酒店", None, *CENTER, BUDGET),
                _hotel("r", "某餐厅", 50, *CENTER, category="restaurant")]

    hotels, note = asyncio.run(fetch_hotels("西安", search_fn=fake))
    assert note == ""
    assert [h.poi_id for h in hotels] == ["h"]   # 关键词带出的餐厅被剔除


def test_pick_budget_ladder_uses_budget_not_just_distance():
    """预算 3000 场景（cap≈2700）：旧逻辑高档/舒适同权且只比距离，预算再高
    也常落回经济型；现在按 cap 优先高档。cap 只决定档位，不无限抬价。"""
    near_budget = _hotel("b", "近的经济型", None, CENTER[0], CENTER[1], BUDGET)
    far_luxury = _hotel("l", "远的高档", None, CENTER[0] + 0.02, CENTER[1], LUXURY)
    poi, _ = pick(center=CENTER, cap=2700, hotels=[near_budget, far_luxury])
    assert poi.poi_id == "l"

    # 预算只够舒适档时选舒适，不会越级选高档
    near_comfort = _hotel("c", "近的舒适", None, CENTER[0], CENTER[1], COMFORT)
    poi2, _ = pick(center=CENTER, cap=600, hotels=[far_luxury, near_comfort])
    assert poi2.poi_id == "c"
