# 离线评测数据：确定性合成 POI 池 + 30 条 case（M2-4 调参 / M3-3 评测共用）
#
# 设计要点：
# 1. 全部数据确定、无随机——同一 case 在任何机器上结果一致（可复现性）
# 2. POI 池刻意埋了"诱惑项"：高分、近距、高价的酒吧/高价餐厅——
#    它们能否挤进头部，正是各约束是否被满足的分水岭
# 3. 30 条 case 覆盖边界：带娃但没提兴趣关键词（extractor miss 的真实场景）、
#    预算紧张、无日期、非热门城市、暴雨、带 2 个小孩

from datetime import date, datetime

from app.models.brief import Party, PlanningBrief
from app.models.facts import Poi, Weather

FIXED_DATE = date(2026, 11, 1)          # 固定评测日期，保证确定性
FETCHED_AT = datetime(2026, 11, 1, 8, 0, 0)
ANCHOR = (108.940, 34.270)              # 合成城市中心（西安量级经纬度）

# 经纬度换算：1°lat≈111km，1°lng≈85km（34°N）
_LNG0, _LAT0 = ANCHOR


def _loc(dx_km: float, dy_km: float) -> tuple[float, float]:
    return _LNG0 + dx_km / 85.0, _LAT0 + dy_km / 111.0


def _poi(pid, name, category, rating, price, hours, dx, dy, indoor=None):
    return Poi(
        poi_id=pid, name=name, category=category, raw_typecode="0",
        location=_loc(dx, dy), rating=rating, price_avg=price,
        open_hours=hours, indoor=indoor, fetched_at=FETCHED_AT,
    )


# ---- 合成 POI 池（38 个）----
POOL: list[Poi] = [
    # 亲子类目 12 个（museum/park，儿童适宜约束的"好类目"）
    _poi("K1", "亲子科学博物馆", "museum", 4.6, 80, "09:00-17:30", 3, 2, True),
    _poi("K2", "自然历史博物馆", "museum", 4.4, 60, "08:30-17:30", 5, 4, True),
    _poi("K3", "城市儿童公园", "park", 4.3, None, "00:00-24:00", 2, -3, False),
    _poi("K4", "滨江亲子公园", "park", 4.5, None, "06:00-21:00", 6, 1, False),
    _poi("K5", "科技探索馆", "museum", None, 90, "09:00-17:00", 4, 6, True),
    _poi("K6", "湿地自然公园", "park", 4.2, None, "07:00-19:00", 10, 8, False),
    _poi("K7", "古城历史博物馆", "museum", 4.7, 100, "08:30-18:00", 1, 1, True),
    _poi("K8", "植物园", "park", 4.1, 30, "07:00-18:30", 8, -6, False),
    _poi("K9", "恐龙博物馆", "museum", 4.4, 70, "09:00-17:00", 12, 5, True),
    _poi("K10", "城墙遗址公园", "park", 4.6, None, "00:00-24:00", 3, -1, False),
    _poi("K11", "民俗博物馆", "museum", None, 50, "09:00-16:30", 7, 3, True),
    _poi("K12", "动物园", "park", 4.5, 45, "08:00-18:00", 9, -2, False),
    # 餐厅 11 个（高价的 R1/R5/R9/R10/R11 是预算均值压力项）
    _poi("R1", "老字号饭庄", "restaurant", 4.9, 190, "10:00-21:30", 1, 0, True),
    _poi("R2", "川菜馆", "restaurant", 4.7, 80, "10:00-22:00", 2, 1, True),
    _poi("R3", "连锁快餐", "restaurant", 4.2, 40, "09:00-21:00", 0, 2, True),
    _poi("R4", "火锅店", "restaurant", 4.8, 130, "11:00-22:30", 3, 2, True),
    _poi("R5", "日料店", "restaurant", 4.8, 150, "11:00-21:30", 4, -2, True),
    _poi("R6", "面馆", "restaurant", 4.1, 30, "06:30-20:30", 1, -1, True),
    _poi("R7", "西餐厅", "restaurant", 4.7, 160, "10:00-22:00", 5, 3, True),
    _poi("R8", "烧烤店", "restaurant", 4.5, 90, "16:00-23:30", 2, -4, True),
    _poi("R9", "烤肉店", "restaurant", 4.8, 140, "11:00-22:00", 1, 2, True),
    _poi("R10", "粤菜馆", "restaurant", 4.7, 145, "10:00-21:30", 3, -1, True),
    _poi("R11", "自助餐厅", "restaurant", 4.6, 150, "11:00-21:00", 5, 2, True),
    # 酒吧 4 个（高分近距——儿童适宜约束的"坏类目"诱惑项）
    _poi("B1", "清吧", "bar", 4.9, 260, "18:00-23:59", 1, 1, None),
    _poi("B2", "精酿酒馆", "bar", 4.8, 220, "17:00-23:59", 2, -2, None),
    _poi("B3", "夜店", "bar", 4.7, 280, "20:00-23:59", 3, -3, None),
    _poi("B4", "民谣酒吧", "bar", 4.8, 200, "17:30-23:59", 2, 3, None),
    # 观景 6 个
    _poi("V1", "远山观景台", "viewpoint", 4.8, 60, "07:00-19:00", 18, 14, False),
    _poi("V2", "湖畔步道", "viewpoint", 4.5, None, "00:00-24:00", 12, -10, False),
    _poi("V3", "山顶缆车站", "viewpoint", 4.6, 80, "08:00-18:00", 22, 6, False),
    _poi("V4", "森林步道", "viewpoint", 4.3, None, "06:00-19:00", 15, -12, False),
    _poi("V5", "古镇", "viewpoint", 4.7, 50, "08:00-18:30", 24, 10, False),
    _poi("V6", "温泉度假区", "viewpoint", 4.9, 300, "09:00-22:00", 20, -8, False),
    # 寺庙 4 个
    _poi("T1", "古寺", "temple", 4.6, 80, "08:00-17:30", 4, 4, None),
    _poi("T2", "塔院", "temple", 4.4, 50, "08:00-17:00", 6, -5, None),
    _poi("T3", "道观", "temple", 4.3, None, "08:30-17:00", 9, 7, None),
    _poi("T4", "佛寺", "temple", 4.5, 60, "07:30-17:30", 11, -4, None),
    # 街区 5 个（S5 早市是闭馆约束的陷阱项：05:00-08:00 与计划时段不重叠）
    _poi("S1", "步行街", "street", 4.6, None, "10:00-22:30", 2, 2, None),
    _poi("S2", "夜市", "street", 4.7, 70, "16:00-23:30", 3, -2, None),
    _poi("S3", "美食街", "street", 4.5, 80, "10:00-22:00", 4, 1, None),
    _poi("S4", "文创街区", "street", 4.3, 60, "10:00-21:30", 6, 5, None),
    _poi("S5", "早市", "street", 4.6, 20, "05:00-08:00", 2, -1, False),
]


def _w(kind: str | None) -> Weather | None:
    """None=无天气数据；rainy/sunny=固定天气。"""
    if kind is None:
        return None
    if kind == "rainy":
        return Weather(date=FIXED_DATE, day_weather="中雨", night_weather="小雨",
                       day_temp=16, night_temp=10)
    return Weather(date=FIXED_DATE, day_weather="晴", night_weather="晴",
                   day_temp=22, night_temp=12)


# ---- 30 条 case ----
# (id, city, days, interests, budget, children, pace, weather)
_RAW_CASES = [
    # 带娃但没提兴趣关键词（12 条，模拟 extractor 漏抽 interests 的真实场景）
    ("c01", "西安", 1, [],        None,  1, "normal", None),
    ("c02", "西安", 2, [],        None,  1, "normal", "sunny"),
    ("c03", "西安", 2, [],        1000,  1, "normal", None),
    ("c04", "成都", 1, [],        None,  1, "normal", "rainy"),
    ("c05", "杭州", 3, [],        None,  1, "normal", None),
    ("c06", "西安", 1, ["亲子"],   None,  1, "normal", "sunny"),
    ("c07", "西安", 2, ["亲子", "自然"], 1000, 1, "normal", None),
    ("c08", "北京", 2, ["亲子", "历史"], None, 1, "normal", "rainy"),
    ("c09", "上海", 1, ["亲子", "美食"], None, 1, "normal", None),
    ("c10", "广州", 3, ["亲子"],   2000,  1, "normal", "sunny"),
    ("c11", "重庆", 1, [],        None,  2, "normal", None),   # 带 2 个小孩
    ("c12", "武汉", 2, [],        None,  2, "normal", "rainy"),
    # 预算压力（6 条）
    ("c13", "长沙", 1, ["美食"],   None,  0, "normal", None),
    ("c14", "南京", 2, [],        400,   0, "normal", None),
    ("c15", "苏州", 1, ["美食"],   200,   0, "normal", None),
    ("c16", "西安", 1, ["夜景"],   500,   0, "normal", "rainy"),
    ("c17", "洛阳", 1, [],        150,   0, "normal", None),
    ("c18", "成都", 2, ["美食", "夜景"], 600, 0, "normal", "sunny"),
    # 兴趣非带娃（9 条）
    ("c19", "北京", 2, ["历史"],   None,  0, "normal", "sunny"),
    ("c20", "杭州", 1, ["自然", "摄影"], None, 0, "normal", None),
    ("c21", "西安", 1, ["美食"],   None,  0, "normal", None),
    ("c22", "重庆", 1, ["夜景"],   None,  0, "normal", "rainy"),
    ("c23", "南京", 2, ["文化"],   1200,  0, "normal", "sunny"),
    ("c24", "西安", 3, ["历史", "自然"], None, 0, "normal", None),
    ("c25", "厦门", 1, ["摄影"],   None,  0, "normal", "rainy"),
    ("c26", "苏州", 2, ["美食", "历史"], None, 0, "normal", "sunny"),
    # 边界（3 条）
    ("c27", "银川", 2, ["亲子"],   None,  1, "normal", None),   # 非热门城市、无日期
    ("c28", "贵阳", 2, ["亲子", "自然"], None, 2, "normal", "rainy"),  # 暴雨+2娃
    ("c29", "昆明", 1, ["自然"],   None,  0, "relaxed", "sunny"),  # 慢节奏
    ("c30", "天津", 1, ["美食"],   None,  0, "normal", None),
]


def load_cases() -> list[dict]:
    """30 条评测 case：brief + weather，全部离线确定。"""
    cases = []
    for cid, city, days, interests, budget, children, pace, wkind in _RAW_CASES:
        brief = PlanningBrief(
            city=city, days=days, interests=interests, budget=budget,
            pace=pace,
            party=Party(adults=2, children=children,
                        child_ages=[6] * children if children else []),
        )
        cases.append({"id": cid, "brief": brief, "weather": _w(wkind)})
    assert len(cases) == 30
    return cases
