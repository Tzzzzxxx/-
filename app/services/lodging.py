# 住宿层：白天行程排完之后，按当天动线的质心选酒店，用剩余预算倒推每间夜上限。
#
# 三个决定，每个都有为什么：
# 1. 酒店不进 Block。Block 占的是白天时间轴 [start, end]，酒店不占时间。
#    放进 Block 会被渲染成"19:00-20:00 的景点"，还会挤掉一个景点位。
#    所以它是 DayPlan.lodging_poi_id —— 和 Block 一样，只存 id 不存展示值。
# 2. 先排程、再选酒店。酒店要服务白天动线；先定酒店再排程，用户住得偏，
#    后面所有景点都得围着它转。行程定完，质心才有意义。
# 3. 预算倒推，不猜档次。"找个中档酒店"是编的；
#    剩余预算 ÷ 间夜数 = 每间夜能花多少，这个数可以算，也可以解释给用户听。
#
# ⚠️ 2026-11-15 实测：高德 place/text 与 place/around 对住宿类目**都不返回
# business.cost**（连查 3 种写法，30 条样本 0 条有价）。所以房价没有事实源，
# 不自动写进总价。这里的做法是：
#   - 算得出「每间夜预算」→ 这个数来自预算，是真实的；
#   - 选哪家用「档位（经济型/三星级…，来自高德 type 字段）+ 距离」；
#   - 对外明说房价需自行核实；房价可由用户手填，或手动选择参考价估算
#     （services/hotel_estimate.py，price_source="estimate"，不是实时报价）。

from __future__ import annotations

import logging
import math
from typing import Awaitable, Callable

from app.ablate import enabled as _ablate
from app.models.brief import Party
from app.models.facts import Poi

logger = logging.getLogger(__name__)

ROOM_CAPACITY = 2        # 每间住 2 人：高德不返回床型/可住人数，按标间估，宁可多开一间
SEARCH_RADIUS_M = 3000   # 当天动线质心 3km 内优先

# 档位词表（顺序敏感：先具体后宽泛）。全部来自高德 type 串，不是我们编的分类。
_TIER_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("budget", ("经济型", "快捷", "旅馆", "招待所", "民宿", "公寓", "青年旅舍")),
    ("comfort", ("三星", "四星", "精品", "商务")),
    ("luxury", ("五星", "豪华", "高档")),
]

# 品牌兜底：高德 type 常常只给到"宾馆酒店"这一层（实测 60 条里大部分如此），
# 光看 type 全是 unknown，预算就完全影响不到选择。连锁品牌的定位是公开常识，
# 用它补一层启发式——只影响排序，不对外输出任何价格数字。
_BRAND_TIERS: list[tuple[str, tuple[str, ...]]] = [
    ("budget", ("如家", "汉庭", "7天", "七天", "布丁", "锦江之星", "格林豪泰",
                "城市便捷", "尚客优", "派酒店", "速8", "oyo")),
    ("comfort", ("全季", "桔子", "亚朵", "维也纳", "丽枫", "麗枫", "欢朋",
                 "智选假日", "美居", "和颐", "漫心", "桔子水晶")),
    ("luxury", ("香格里拉", "希尔顿", "万豪", "喜来登", "洲际", "凯悦",
                "威斯汀", "索菲特", "君悦", "华尔道夫", "丽思")),
]
TIER_ZH = {"budget": "经济型", "comfort": "舒适型", "luxury": "高档型", "unknown": "档次未知"}

# 每间夜预算 → 优先哪一档。**这是推荐阈值，不是价格断言**：
# 只决定排序先看哪一档，绝不对外说"这家房价 X 元"。
# 阈值取一线城市各档参考价上限（见 hotel_estimate.py）：cap<450 选经济，
# 450–900 选舒适，≥900 选高档——保证"按预算推荐的档位"不会反超 cap。
TIER_CAP = {"budget": 450, "comfort": 900}
_TIER_INDEX = {"budget": 0, "comfort": 1, "luxury": 2}

SearchFn = Callable[..., Awaitable[list[Poi]]]


def nights_of(days: int) -> int:
    """去 N 天住 N-1 晚。一天往返不住；按 N 晚排是编的——最后一晚用户已经返程。"""
    return max(0, days - 1)


def rooms_of(party: Party) -> int:
    """几间房 = ceil(人数 / 2)。3 个人开 2 间，不让 3 个人挤 1 间标间。"""
    n = max(1, party.adults + party.children)
    return max(1, math.ceil(n / ROOM_CAPACITY))


def centroid(pois: list[Poi]) -> tuple[float, float] | None:
    """当天动线的中心 = 所有 POI 坐标的算术平均。

    不用"离第一个景点最近"：行程是连续移动的，住中间两头都近；
    锚在第一个点会让晚上回酒店要横穿全城。
    """
    if not pois:
        return None
    return (sum(p.location[0] for p in pois) / len(pois),
            sum(p.location[1] for p in pois) / len(pois))


def _km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """经纬度近似距离（km）。同城范围内够用，不为选酒店引依赖。"""
    dlng = (a[0] - b[0]) * 111.0 * math.cos(math.radians((a[1] + b[1]) / 2))
    dlat = (a[1] - b[1]) * 111.0
    return math.hypot(dlng, dlat)


def tier_of(poi: Poi) -> str:
    """酒店档位：先读高德 type（权威），读不出再看连锁品牌名（启发式）。

    type 优先是因为它是平台标注；品牌只用来补"宾馆酒店"这种没有档次的泛类。
    两边都读不出就是 unknown——不猜，排序时当作"不匹配也不惩罚"。
    """
    label = poi.type_label or ""
    for tier, kws in _TIER_RULES:
        if any(kw in label for kw in kws):
            return tier
    name = poi.name or ""
    for tier, kws in _BRAND_TIERS:
        if any(kw in name.lower() for kw in kws):
            return tier
    return "unknown"


def nightly_cap(*, budget: float | None, known_total: float | None,
                rooms: int, nights: int) -> float | None:
    """每间夜能花多少 = (预算 − 已知花费) ÷ 间夜数。

    返回值语义（三态，和 _fit_open_hours 同一套思路）：
      None  → 不设上限。两种来源：用户没说预算 / 不住店。
      > 0   → 每间夜的预算上限（用来推荐档位）。
      <= 0  → 算得出来但不够。调用方必须把它变成一条 warning，
              而不是硬塞一间贵的或者悄悄不写住宿。
    """
    if budget is None or nights <= 0:
        return None
    return (budget - (known_total or 0)) / (rooms * nights)


def _desired_tier(cap: float | None) -> int | None:
    """每间夜预算够哪一档——预算越宽选越高档，而不是档位封顶后不再变化。"""
    if cap is None:
        return None
    if cap < TIER_CAP["budget"]:
        return _TIER_INDEX["budget"]
    if cap < TIER_CAP["comfort"]:
        return _TIER_INDEX["comfort"]
    return _TIER_INDEX["luxury"]


def _tier_rank(tier: str, cap: float | None) -> int:
    """预算 → 档位偏好。返回 0 表示"优先看"，数字越大越靠后。

    2026-12-20 改：旧逻辑 cap≥600 后舒适/高档同权、只比距离，预算 3000
    也常选到经济型（按参考价 170 计，总花费永远远小于预算）。现在按
    "预算能撑哪一档就优先那一档"排序：预算只决定**档位**（最高到高档），
    不会无限抬高房价。未知档位排在匹配档之后、邻档之前，不因未知就被排除。
    """
    desired = _desired_tier(cap)
    if desired is None:
        return 0
    if tier == "unknown":
        return 1
    return abs(_TIER_INDEX[tier] - desired) * 2


async def fetch_hotels(city: str, *,
                       search_fn: SearchFn | None = None
                       ) -> tuple[list[Poi], str]:
    """一次搜出全城酒店池，返回 (酒店, note)。

    为什么用 place/text 全城搜、而不是 place/around 按质心搜：
    around + types=100000 实测会捞出大量长租公寓、招待所（"松林小苑公寓"这种），
    名字根本不像酒店；text + keywords=酒店|宾馆 命中的是宾馆酒店类，档次字段也更全。
    代价是丢掉"附近"约束——所以 pick 里按距离自己滤。
    """
    if search_fn is None:
        from app.tools.amap import search_poi
        search_fn = search_poi
    try:
        hotels = await search_fn(city, ["酒店", "宾馆"], limit=60)
    except Exception as e:  # 住宿是增强项，检索失败不能拖垮整张行程
        logger.warning("[lodging] 酒店检索失败: %s", e)
        return [], f"酒店检索失败，住宿需自行安排（{type(e).__name__}）"
    hotels = [h for h in hotels if h.category != "restaurant"]
    if not hotels:
        return [], "未检索到酒店，住宿需自行安排"
    return hotels, ""


def pick(*, center: tuple[float, float] | None, hotels: list[Poi],
         cap: float | None) -> tuple[Poi | None, str]:
    """从酒店池里选当晚这家，返回 (酒店 | None, note)。

    note 的语义：
      ""            → 正常
      其他          → 降级原因，直接进 DayPlan.warnings 让用户看见

    选法（无房价时的主路径）：
      先按"离当天动线质心 3km 内"筛（滤不剩就放宽到全城），
      再按 档位匹配预算 → 距离 → 评分 排序。
    """
    if _ablate("lodging"):
        return None, ""
    if center is None:
        return None, "缺少位置信息，未安排住宿"
    if cap is not None and cap <= 0:
        # 明确说不够，不硬凑：用户要么加预算要么减一天
        return None, "剩余预算不足以覆盖住宿，可考虑提高预算或减少天数"
    if not hotels:
        return None, "未检索到酒店，住宿需自行安排"

    def dist(h: Poi) -> float:
        return _km(center, h.location)

    max_km = SEARCH_RADIUS_M / 1000
    pool = [h for h in hotels if dist(h) <= max_km] or hotels

    priced = [h for h in pool if h.price_avg is not None]
    if priced:
        # 有价就按价筛（当前高德不返回，留着是为了将来接入房价源时自动生效）
        fit = [h for h in priced if cap is None or h.price_avg <= cap]
        if fit:
            return min(fit, key=dist), ""
        cheap = min(priced, key=lambda h: h.price_avg)
        return cheap, (f"预算内无合适酒店，已选最便宜的一家"
                       f"（参考价 ¥{cheap.price_avg:.0f}/晚，超上限 ¥{cheap.price_avg - cap:.0f}）")

    # 无房价（当前常态）：档位 + 距离。不知道价格 ≠ 太贵，不能因此筛掉任何一家。
    best = min(pool, key=lambda h: (_tier_rank(tier_of(h), cap), dist(h),
                                    -(h.rating or 0)))
    return best, ""

