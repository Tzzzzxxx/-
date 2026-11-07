# 排序器：硬过滤 + 加权打分 + 天气修正（设计文档 §5.1 / §5.2）
# 纯函数、无网络、无随机 —— 同一输入两次运行结果必须完全一致（可复现性是选规则引擎的核心理由）
#
# 硬过滤的 5 条里，第 1 条（adcode 归属城市）不在这里实现：
# search_poi 用 city_limit=true 已在源头限定城市，重复过滤没有信息增量。

from __future__ import annotations

import math
import re
import datetime as dt
from dataclasses import dataclass, field

from app.ablate import enabled as _ablate
from app.models.brief import PlanningBrief
from app.models.facts import Poi, Weather

# ---- 可调参数（M2-4 会挪进 config，先集中放在一个 dataclass 里）----

@dataclass
class RankParams:
    w_pref: float = 0.30       # 兴趣命中
    w_quality: float = 0.25    # 质量（评分）
    w_proximity: float = 0.20  # 距锚点近
    w_novelty: float = 0.15    # 多样性
    w_budget: float = 0.10     # 预算合适
    kid_boost: float = 0.0     # 带娃时亲子类目加成（M1 基线 0；调优后非 0）
    max_distance_km: float = 30.0
    default_quality: float = 0.5   # rating=None 时的中性分（填 0 会让小众景点永远排不上）
    default_budget_fit: float = 0.7

    @classmethod
    def from_settings(cls) -> "RankParams":
        """从 config 读取当前生效参数——线上调参只改 .env，不改代码。"""
        from app.config import settings
        return cls(
            w_pref=settings.RANK_W_PREF,
            w_quality=settings.RANK_W_QUALITY,
            w_proximity=settings.RANK_W_PROXIMITY,
            w_novelty=settings.RANK_W_NOVELTY,
            w_budget=settings.RANK_W_BUDGET,
            kid_boost=settings.RANK_KID_BOOST,
            max_distance_km=settings.RANK_MAX_DISTANCE_KM,
        )


# interests 标签 → 命中的类目集（pref_match 的查表；name 关键词单独匹配）
_INTEREST_CATEGORIES: dict[str, set[str]] = {
    "亲子": {"museum", "park"},
    "历史": {"museum", "temple", "viewpoint"},
    "自然": {"park", "viewpoint"},
    "美食": {"restaurant", "street"},
    "夜景": {"street", "viewpoint"},
    "摄影": {"viewpoint", "street"},
    "文化": {"museum", "temple"},
}

# 儿童适宜/不适宜类目（儿童适宜约束的判定依据，与 ranker 的 kid_boost 共用口径）
_KID_GOOD_CATEGORIES = {"museum", "park"}
_KID_BAD_CATEGORIES = {"bar", "club", "ktv"}


def _has_kids(brief: PlanningBrief) -> bool:
    return bool(brief.party and (brief.party.children or 0) > 0)


@dataclass
class RankResult:
    ranked: list[Poi] = field(default_factory=list)
    alternates: list[tuple[Poi, str]] = field(default_factory=list)  # (POI, 落选原因)


def _parse_open_intervals(open_hours: str) -> list[tuple[dt.time, dt.time]] | None:
    """从自由格式营业时间字符串里提取所有 HH:MM-HH:MM 区间。
    非法片段（"24:00" 这种）跳过；一个都解析不了 → None
    （unverified，不剔除——设计文档 §12）。"""
    pairs = re.findall(r"(\d{1,2}:\d{2})\s*[-–~至到]\s*(\d{1,2}:\d{2})", open_hours)
    intervals = []
    for s, e in pairs:
        sh, sm = map(int, s.split(":"))
        eh, em = map(int, e.split(":"))
        if max(sh, eh) > 23 or min(sm, em) > 59:  # "24:00" 等脏数据 → 丢弃该片段
            continue
        intervals.append((dt.time(sh, sm), dt.time(eh, em)))
    return intervals or None


def _hard_filter_reason(
    poi: Poi,
    brief: PlanningBrief,
    params: RankParams,
    anchor: tuple[float, float] | None,
    day_start: dt.time,
    day_end: dt.time,
) -> str | None:
    """返回落选原因字符串；None = 通过硬过滤。"""
    # 规则2：category 或名称命中 avoid
    for kw in brief.avoid:
        if kw == poi.category or kw in poi.name:
            return f"命中避讳项「{kw}」"

    # 规则4：距锚点直线距离超 30km（防止跨区乱串）
    if anchor is not None:
        d_km = _haversine_km(poi.location, anchor)
        if d_km > params.max_distance_km:
            return f"距锚点 {d_km:.0f}km，超出 {params.max_distance_km:.0f}km"

    # 规则3：已知营业时间与计划时段完全不重叠（解析失败不算）
    if poi.open_hours:
        intervals = _parse_open_intervals(poi.open_hours)
        if intervals is not None:
            overlaps = any(
                not (end <= day_start or start >= day_end)
                for start, end in intervals
            )
            if not overlaps:
                return f"营业时间({poi.open_hours})与计划时段不重叠"

    # 规则5：单人票价超日均预算（累计预算的动态控制在排程器做，这里是静态拦截）
    if not _ablate("budget_filter") and brief.budget is not None and poi.price_avg is not None:
        days = brief.days if brief.days and brief.days > 0 else 1
        if poi.price_avg > brief.budget / days:
            return f"人均{poi.price_avg:.0f}元超出日均预算{brief.budget / days:.0f}元"

    return None


def _haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """两点球面距离（km）。输入 (lng, lat)。"""
    lng1, lat1, lng2, lat2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlat, dlng = lat2 - lat1, lng2 - lng1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(h))


def _pref_match(poi: Poi, interests: list[str]) -> float:
    """命中 interests 标签数 / 标签总数；无 interests → 0.5 中性。"""
    if not interests:
        return 0.5
    hits = 0
    for tag in interests:
        if poi.category in _INTEREST_CATEGORIES.get(tag, set()):
            hits += 1
        elif tag in poi.name:  # 名字含完整标签词才算命中（不能按单字匹配）
            hits += 1
    return hits / len(interests)


def _weather_multiplier(poi: Poi, weather: Weather | None) -> float:
    """雨天把 indoor 景点顶上去（乘法修正，作用于最终 score）。"""
    if weather is None or not weather.is_rainy:
        return 1.0
    if poi.indoor is True:
        return 1.30
    if poi.indoor is False:
        return 0.60
    return 0.85  # indoor 未知，轻度降权


def _score(
    poi: Poi,
    brief: PlanningBrief,
    params: RankParams,
    weather: Weather | None,
    anchor: tuple[float, float] | None,
    selected: list[Poi],
) -> float:
    """§5.2 加权打分。novelty 依赖已选集合，由 rank() 的贪心迭代提供。"""
    pref = _pref_match(poi, brief.interests)

    if poi.rating is not None:
        quality = min(1.0, max(0.0, (poi.rating - 3.5) / 1.5))
    else:
        quality = params.default_quality  # None 走 0.5 而不是 0

    if anchor is not None:
        proximity = math.exp(-_haversine_km(poi.location, anchor) / 5.0)
    else:
        proximity = 0.5  # 无锚点（如还没选锚点）时取中性

    if selected:
        same = sum(1 for s in selected if s.category == poi.category)
        novelty = 1.0 - same / len(selected)
    else:
        novelty = 1.0

    if brief.budget is not None and poi.price_avg is not None:
        days = brief.days if brief.days and brief.days > 0 else 1
        budget_fit = min(1.0, max(0.0, 1.0 - poi.price_avg / (brief.budget / days)))
    else:
        budget_fit = params.default_budget_fit

    score = (
        params.w_pref * pref
        + params.w_quality * quality
        + params.w_proximity * proximity
        + params.w_novelty * novelty
        + params.w_budget * budget_fit
    )
    # 带娃加成：乘法作用于加权总分（kid_boost=0 时等价于 M1 基线，不改变行为）
    if params.kid_boost and _has_kids(brief) and poi.category in _KID_GOOD_CATEGORIES:
        score *= 1.0 + params.kid_boost
    return score * _weather_multiplier(poi, weather)


def rank(
    pois: list[Poi],
    brief: PlanningBrief,
    *,
    weather: Weather | None = None,
    anchor: tuple[float, float] | None = None,
    day_start: dt.time = dt.time(9, 0),
    day_end: dt.time = dt.time(21, 0),
    params: RankParams | None = None,
) -> RankResult:
    """主入口：先硬过滤，再贪心迭代打分排序。

    贪心迭代：每轮从剩余候选里选当前得分最高者，选完更新 novelty。
    全程无随机、无时间依赖 → 可复现、可解释、可调参。
    """
    params = params or RankParams()
    result = RankResult()

    pool: list[Poi] = []
    for poi in pois:
        reason = _hard_filter_reason(poi, brief, params, anchor, day_start, day_end)
        if reason is None:
            pool.append(poi)
        else:
            result.alternates.append((poi, reason))

    remaining = list(pool)
    selected: list[Poi] = []
    while remaining:
        # sorted 是稳定排序，分相同取列表靠前者 → 同输入结果确定
        best = max(remaining, key=lambda p: _score(p, brief, params, weather, anchor, selected))
        result.ranked.append(best)
        selected.append(best)
        remaining.remove(best)

    return result
