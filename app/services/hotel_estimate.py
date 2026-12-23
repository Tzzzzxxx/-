"""酒店参考价估算（离线、仅作预算规划，不是实时报价）。

背景：
- 高德开放平台对住宿类目实测 0/30 返回 business.cost（无房价字段）；
- 海外聚合 API（SerpApi 等）注册受阻且依赖额度，不适合课程离线复现。
所以「把住宿算进预算」采用两级方案：
1) 用户手填：最权威，price_source="user"；
2) 用户主动点击「用参考价」：按 城市等级 × 酒店档位 取区间中位价，
   price_source="estimate"，前端标「估算」，手填随时覆盖。

原则不变：不自动把估算价塞进行程。没有用户触发时保持 price_avg=None，
行程照常显示「房价需核实」和每间夜预算。
"""

from __future__ import annotations

from app.models.facts import Poi
from app.services.lodging import tier_of

# 元/晚/间：(下限, 上限, 计入预算的中位价)。
# 一线为基准（已较最初提案整体下调 100 元）；新一线约 ×0.85、其他约 ×0.7，取整到十位。
_TABLE: dict[str, dict[str, tuple[int, int, int]]] = {
    "一线": {
        "budget": (120, 280, 200),
        "comfort": (300, 600, 450),
        "luxury": (600, 1200, 900),
    },
    "新一线": {
        "budget": (100, 240, 170),
        "comfort": (250, 510, 380),
        "luxury": (510, 1020, 760),
    },
    "其他": {
        "budget": (80, 200, 140),
        "comfort": (210, 420, 320),
        "luxury": (420, 840, 630),
    },
}

_TIER1 = {"北京", "上海", "广州", "深圳"}
_NEW_TIER1 = {
    "成都", "重庆", "杭州", "武汉", "苏州", "西安", "南京", "长沙", "天津",
    "郑州", "东莞", "青岛", "昆明", "宁波", "合肥",
}
_TIER_LABEL = {"budget": "经济型", "comfort": "舒适型", "luxury": "高档型"}
SOURCE = "estimate"


def normalize_city(city: str | None) -> str:
    """“西安市” → “西安”；空值 → 空串。"""
    return (city or "").strip().rstrip("市")


def city_level(city: str | None) -> str:
    c = normalize_city(city)
    if c in _TIER1:
        return "一线"
    if c in _NEW_TIER1:
        return "新一线"
    return "其他"


def estimate_hotel_price(city: str | None, hotel: Poi) -> dict:
    """按城市等级与酒店档位给出参考价。

    档位读不出来（高德 type 只到“宾馆酒店”且品牌不在词表）时按舒适型估，
    宁可中性，不按最低档低估。估算必须由调用方显式触发，本函数不写任何状态。
    """
    raw = tier_of(hotel)
    tier = raw if raw in ("budget", "comfort", "luxury") else "comfort"
    level = city_level(city)
    low, high, mid = _TABLE[level][tier]
    label = _TIER_LABEL[tier]
    return {
        "price": float(mid),
        "low": float(low),
        "high": float(high),
        "tier": label,
        "tier_key": tier,
        "city_level": level,
        "source": SOURCE,
        "note": (f"{level}城市·{label}参考区间 ¥{low}–{high}/晚·间，"
                 f"按中位价 ¥{mid} 计入预算（估算，非实时报价）"),
    }
