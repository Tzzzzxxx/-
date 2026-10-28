# 交通费估算（2026-10-28 用户实测反馈"为什么不算交通费"后新增）
#
# 为什么是"估算"而不是事实：高德路径 API 只返回耗时+距离，不返回票价
# （地铁计价、打车实时计价都没有事实源）。架构铁律是"行程里的钱必须是
# 工具事实"，所以这里产出的数字：
#   1. 只出现在 payload 的 transport_cost 字段，前端标注"估算"；
#   2. 不进事实一致率审计（audit_plan 不管它）；
#   3. 费率全部走 config，不同城市行情改 .env 即可。
# 口径：步行 0 元；地铁按固定单程估；打车按"起步价 + 超出里程 × 单价"。

from __future__ import annotations

from app.config import settings
from app.models.plan import TravelLeg, TripPlan


def estimate_leg_fare(leg: TravelLeg) -> float:
    """单段交通费估算。距离未知（路径服务失败）按 0 算——宁可低估不瞎猜。"""
    if leg.mode == "walk" or leg.distance_m is None:
        return 0.0
    if leg.mode == "transit":
        return settings.TRANSIT_FARE_EST
    km = leg.distance_m / 1000
    return settings.TAXI_BASE_FARE + settings.TAXI_PER_KM * max(0.0, km - settings.TAXI_BASE_KM)


def plan_transport_cost(plan: TripPlan) -> float | None:
    """整份行程的交通费估算总和（各段 travel_from_prev 求和）。
    没有任何路径段（理论不会发生）返回 None，前端显示 —。"""
    legs = [b.travel_from_prev
            for d in plan.days for b in d.blocks if b.travel_from_prev]
    if not legs:
        return None
    return round(sum(estimate_leg_fare(l) for l in legs), 1)
