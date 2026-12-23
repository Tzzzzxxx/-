# 排程器：时间轴 + 午/晚餐强制插入 + 收工砍尾 + 亲子保护（设计文档 §5.3）
#
# 可测试性设计：路径计算依赖用 route_fn 注入——
#   生产链路传 amap.route（真实高德），测试注入返回固定 TravelLeg 的假函数。
# 排程全程用"分钟整数"计算（datetime.time 相加很别扭），出口处才转 time。
# 时间轴上的所有 start/end 都由 cursor 推导，不重叠是结构保证而非事后校验。

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Awaitable, Callable

from app.ablate import enabled as _ablate

from app.config import settings
from app.models.brief import PlanningBrief
from app.models.facts import Poi, Weather
from app.models.plan import Block, DayPlan, TravelLeg
import re

from app.services.ranker import RankParams, rank

# 各类目默认停留分钟（§5.3；未列出的类目按 60 兜底）
STAY_MIN = {
    "museum": 120,
    "street": 90,
    "park": 60,
    "temple": 75,
    "viewpoint": 90,
    "restaurant": 60,
    "other": 60,
}
MEAL_MIN = 60

# 收工时间按 pace（§5.3.6）
PACE_END_MIN = {"relaxed": 19 * 60 + 30, "normal": 21 * 60, "packed": 22 * 60}

DAY_START_MIN = 9 * 60          # 09:00 起
LUNCH_TRIGGER_MIN = 11 * 60 + 30
LUNCH_CROSS_MIN = 12 * 60 + 30  # 景点会跨过 12:30 → 先插午餐
DINNER_TRIGGER_MIN = 16 * 60 + 30
DINNER_CROSS_MIN = 18 * 60 + 30
KID_TRAVEL_CAP_MIN = 60         # 亲子：单日累计移动上限
KID_MAX_SIGHTS = 3              # 亲子：POI 数上限
MAX_SIGHTS_PER_DAY = 3          # 默认锚点 1 + 顺路 2（§5.3.2 "挑 2–3 个"取 3）；
                                # 可经 .env PLAN_MAX_SIGHTS_PER_DAY 调大
MEAL_TOPN_NEAREST = 5           # 选餐：分数前 5 里挑离当前位置最近的（M3 修复：
                                # 死守第一名曾把晚餐推到收工之后）
FALLBACK_TRAVEL_MIN = 30        # 路径服务失败时的保守排程估计（展示层显示"待核实"）

RouteFn = Callable[[tuple[float, float], tuple[float, float], str], Awaitable[TravelLeg]]


def _fit_open_hours(open_hours: str | None, earliest_start: int,
                    stay: int) -> int | None:
    """营业时间约束（M3-3 评测驱动补上）：返回能容纳 [s, s+stay] 的起始分钟。
    有确证营业区间时，块必须整体落在某个区间内（允许推迟开始=等待开门）；
    放不进任何区间 → None（调用方换下一个候选）。
    无营业时间/解析失败 = unverified → 不拦（§12 宁可将就，不可错杀）。"""
    if not open_hours or _ablate("open_hours"):
        return earliest_start
    pairs = re.findall(r"(\d{1,2}:\d{2})\s*[-–~至到]\s*(\d{1,2}:\d{2})", open_hours)
    intervals = []
    for s, e in pairs:
        sh, sm = map(int, s.split(":"))
        eh, em = map(int, e.split(":"))
        if max(sh, eh) > 23 or min(sm, em) > 59:
            continue  # "24:00" 这类解析不了的片段跳过（M1-6 踩过的坑）
        intervals.append((sh * 60 + sm, eh * 60 + em))
    if not intervals:
        return earliest_start
    for o, c in intervals:
        start = max(earliest_start, o)
        if start + stay <= c:
            return start
    return None


def _warn(warnings: list[str], msg: str) -> None:
    """同一句降级文案只记一次（午/晚餐各自失败时别刷屏）。"""
    if msg not in warnings:
        warnings.append(msg)


def _dist_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """球面距离粗算（km），只用于同组候选比较远近，不用于展示。"""
    import math

    lat1, lon1, lat2, lon2 = map(math.radians, (a[1], a[0], b[1], b[0]))
    x = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * math.asin(math.sqrt(x)) * 6371


@dataclass
class ScheduleResult:
    day: DayPlan
    alternates: list[tuple[Poi, str]]      # 硬过滤落选项（排序器透传）
    estimated_cost: float | None           # 一个成人的合计（门票+餐饮），缺则 None
    ticket_cost: float | None = None       # 其中门票部分（人均）：景区 price_avg
    meal_cost: float | None = None         # 其中餐饮部分（人均）：餐厅 price_avg
    # 展示不要直接用 estimated_cost——它是"一个人"的钱。
    # 整单费用走 services/budget.estimate()（乘人数 + 预算比对）。


async def _amap_route(origin, dest, mode) -> TravelLeg:
    from app.tools.amap import route

    return await route(origin, dest, mode)


async def schedule_day(
    pois: list[Poi],
    brief: PlanningBrief,
    *,
    weather: Weather | None = None,
    anchor: tuple[float, float] | None = None,
    route_fn: RouteFn | None = None,
    params: RankParams | None = None,
    used_meal_ids: set[str] | None = None,
) -> ScheduleResult:
    """排一天。输入候选 POI（已含餐厅），输出带时间轴的 DayPlan。
    used_meal_ids：前几天的用过的餐厅（跨天优先换新店，避免三天吃同一家；
    找不到没吃过的才允许复用——保晚餐永远有得吃）。

    失败语义：路径失败不阻塞排程（保守 30 分钟估计，leg.minutes=None 待核实）；
    收工放不下的候选直接丢弃换下一个（§5.3.6），不进 alternates——
    alternates 语义是"硬过滤淘汰"，和"排不下"是两回事。
    """
    route_fn = route_fn or _amap_route
    mode = brief.transport or "walk"
    end_min = PACE_END_MIN.get(brief.pace or "normal", PACE_END_MIN["normal"])
    max_sights = (KID_MAX_SIGHTS if _is_kid_trip(brief)
                  else max(1, int(getattr(settings, "PLAN_MAX_SIGHTS_PER_DAY",
                                          MAX_SIGHTS_PER_DAY))))

    r = rank(pois, brief, weather=weather, anchor=anchor, params=params)
    sights = [p for p in r.ranked if p.category != "restaurant"]
    meals = [p for p in r.ranked if p.category == "restaurant"]  # rank 已按分数降序

    blocks: list[Block] = []
    warnings: list[str] = []
    alternates = list(r.alternates)

    cursor = DAY_START_MIN
    travel_total = 0
    sights_used = 0
    had_lunch = had_dinner = False
    lunch_attempted = dinner_attempted = False   # 每种餐只尝试一次，防警告刷屏
    used_meal_ids: set[str] = set(used_meal_ids or ())
    prev: Poi | None = None

    async def leg_between(from_poi: Poi | None, to_poi: Poi) -> tuple[TravelLeg | None, int]:
        """真实路径耗时；失败降级为保守估计，不让整单崩（§4.2 降级矩阵）。
        起点为 None（当天第一个点）→ leg 为 None。"""
        if from_poi is None:
            return None, 0
        try:
            leg = await route_fn(from_poi.location, to_poi.location, mode)
            minutes = leg.minutes if leg.minutes is not None else FALLBACK_TRAVEL_MIN
        except Exception as e:  # 假函数/真高德的任何失败都按"路径不可用"降级
            import logging

            logging.getLogger(__name__).warning("[scheduler] 路径失败降级: %s", e)
            leg = TravelLeg(mode=mode, minutes=None, distance_m=None)
            minutes = FALLBACK_TRAVEL_MIN
        return leg, minutes

    async def try_meal(kind: str) -> None:
        """到点插餐：选分数最高且未用过的餐厅。
        每种餐只尝试一次（失败不重试——重试只会换一家更远的餐厅刷警告），
        失败原因写一条 warning，不阻塞行程。"""
        nonlocal cursor, had_lunch, had_dinner, travel_total, prev
        nonlocal lunch_attempted, dinner_attempted
        if kind == "lunch":
            if had_lunch or lunch_attempted:
                return
            lunch_attempted = True
        else:
            if had_dinner or dinner_attempted:
                return
            dinner_attempted = True
        label = "午餐" if kind == "lunch" else "晚餐"
        if cursor + MEAL_MIN > end_min:
            _warn(warnings, f"行程过紧，未能安排{label}")
            return
        # 选餐：分数前 5 里挑离当前位置最近的（不是死守第一名——
        # 名气店可能在 10km 外，走过去晚饭就赶不上了）；
        # 全都吃过时复用第一名兜底，保证晚餐有着落
        unused = [m for m in meals if m.poi_id not in used_meal_ids][:MEAL_TOPN_NEAREST]
        ref_loc = (prev.location if prev else anchor) if (prev or anchor) else None
        if unused and ref_loc is not None:
            cand = min(unused, key=lambda m: _dist_km(ref_loc, m.location))
        elif unused:
            cand = unused[0]
        else:
            cand = meals[0] if meals else None
        if cand is None:
            _warn(warnings, "候选中无合适餐厅，未安排用餐")
            return
        leg, travel = await leg_between(prev, cand)
        # 2026-12-21：移动上限只用来砍景点，不再砍正餐。真机（2 大 1 小、打车）：
        # 到 15:00 累计移动正好 60min 封顶，晚饭被「为控制儿童移动量」跳过，
        # 结果一天只剩午饭。少排一个景点叫控制移动量，不吃晚饭不叫。
        # travel_total 照常累加，后续景点仍会因超上限被挡掉。
        used_meal_ids.add(cand.poi_id)
        start = cursor + travel
        # 营业时间约束：确证区间放不下一顿 60 分钟的饭 → 放弃并明说
        fitted = _fit_open_hours(cand.open_hours, start, MEAL_MIN)
        if fitted is None:
            _warn(warnings, f"{label}餐厅营业时间放不下，未安排用餐")
            return
        start = fitted
        end = start + MEAL_MIN
        if end > end_min:  # 极端情况：插餐都超收工 → 放弃
            _warn(warnings, f"行程过紧，未能安排{label}")
            return
        blocks.append(Block(
            start=_to_time(start), end=_to_time(end),
            poi_id=cand.poi_id, travel_from_prev=leg, reason="",
        ))
        cursor = end
        travel_total += travel
        prev = cand
        if kind == "lunch":
            had_lunch = True
        else:
            had_dinner = True

    async def try_sight(poi: Poi) -> bool:
        """尝试放一个景点。放不下返回 False（调用方换下一个），已放的返回 True。"""
        nonlocal cursor, sights_used, travel_total, prev
        leg, travel = await leg_between(prev, poi)
        stay = STAY_MIN.get(poi.category, 60)
        start = cursor + travel
        # 营业时间约束：确证区间放不下（含推迟开门等待）→ 换下一个候选
        fitted = _fit_open_hours(poi.open_hours, start, stay)
        if fitted is None:
            return False
        start = fitted
        end = start + stay
        if end > end_min:                      # §5.3.6 超收工 → 砍
            return False
        if _is_kid_trip(brief) and travel_total + travel > KID_TRAVEL_CAP_MIN:
            return False                       # §5.3.7 亲子移动上限 → 砍
        blocks.append(Block(
            start=_to_time(start), end=_to_time(end),
            poi_id=poi.poi_id, travel_from_prev=leg or None, reason="",
        ))
        cursor = end
        travel_total += travel
        prev = poi
        sights_used += 1
        return True

    for poi in sights:
        if sights_used >= max_sights:
            break
        # 午餐检查：到点了，或放这个景点会跨过午餐时段 → 先插餐
        if not had_lunch:
            stay = STAY_MIN.get(poi.category, 60)
            crosses = cursor + stay >= LUNCH_CROSS_MIN
            if cursor >= LUNCH_TRIGGER_MIN or crosses:
                await try_meal("lunch")
        if not had_dinner and cursor >= DINNER_TRIGGER_MIN:
            await try_meal("dinner")
        await try_sight(poi)

    # 收尾：
    # 景点列排完 / 触到景点数上限（亲子 3 个）时常常下午三四点就收工，cursor
    # 到不了 DINNER_TRIGGER_MIN(16:30)，循环里根本不会尝试晚餐——真机：第 1 天
    # 4 个 block 到 15:00 结束，用户说「晚上换个餐厅」系统回「没有安排餐厅」。
    # 景点打完烊不等于一天打完烊：没吃上的正餐按最早饭点补排。
    if not had_lunch:
        cursor = max(cursor, LUNCH_TRIGGER_MIN)
        await try_meal("lunch")
    if not had_dinner:
        cursor = max(cursor, DINNER_TRIGGER_MIN)
        await try_meal("dinner")

    # 费用按类目分开累加：景区 price_avg 是门票、餐厅 price_avg 是人餐费，
    # 两者的"单位"不同，混成一个数就没法解释，也没法乘人数（2026-11-15）。
    # 这里给的是**一个成人**的合计，乘人数在 services/budget.estimate 里做——
    # 排程器不知道几个人出行，也不该知道。
    by_id = {p.poi_id: p for p in pois}
    placed = [by_id[i] for i in {b.poi_id for b in blocks} if i in by_id]
    ticket_prices = [p.price_avg for p in placed
                     if p.category != "restaurant" and p.price_avg is not None]
    meal_prices = [p.price_avg for p in placed
                   if p.category == "restaurant" and p.price_avg is not None]
    ticket_cost = sum(ticket_prices) if ticket_prices else None
    meal_cost = sum(meal_prices) if meal_prices else None
    known = [v for v in (ticket_cost, meal_cost) if v is not None]
    estimated_cost = sum(known) if known else None

    day = DayPlan(date=None, weather=weather, blocks=blocks, warnings=warnings)
    return ScheduleResult(day=day, alternates=alternates,
                          estimated_cost=estimated_cost,
                          ticket_cost=ticket_cost, meal_cost=meal_cost)


def _is_kid_trip(brief: PlanningBrief) -> bool:
    """带 10 岁以下儿童。没说年龄但 children>0 时保守按亲子处理（宁少勿累）。"""
    if brief.party.children <= 0:
        return False
    ages = brief.party.child_ages
    return not ages or any(a < 10 for a in ages)


def _to_time(minutes: int) -> dt.time:
    """分钟整数 → time。只在出口处转换（§坑：time 相加别扭）。"""
    return dt.time(minutes // 60 % 24, minutes % 60)
