# plan 级约束满足率检查器（M3-3，DESIGN §11 四维度在最终行程上的口径）
#
# 与 M2-4 的 ranker 级检查器（constraints.py）的区别：
# ranker 级检查"排序头部"（排程前的近似），本模块检查**最终 TripPlan**——
# 每一块有精确的 start/end 和确定的 POI，口径可以也更应该更严格：
#   预算   = 全部已排 POI 票价总和 ≤ 预算（estimated_cost，含餐）
#   天数   = 行程天数 == 需求天数，且每天至少 1 个非餐块
#   闭馆   = 每块 [start,end] 必须整体落在该 POI 的确证营业区间内
#            （无营业时间/解析失败 = unverified，不拦——宁可将就，不可错杀）
#   儿童适宜 = 带娃时景点块无 bar 类目，且亲子类目（museum/park）占比 ≥ 0.5
#
# 独立性纪律：不 import scheduler/ranker 内部函数，营业时间解析自行实现。

import datetime as dt
import re

from app.models.brief import PlanningBrief
from app.models.facts import Poi
from app.models.plan import TripPlan

_KID_GOOD = {"museum", "park"}
_KID_BAD = {"bar", "club", "ktv"}
_KID_SHARE_MIN = 0.5


def _intervals(open_hours: str | None) -> list[tuple[dt.time, dt.time]] | None:
    """与排程器同口径的营业时间解析；None = unverified（不拦）。"""
    if not open_hours:
        return None
    pairs = re.findall(r"(\d{1,2}:\d{2})\s*[-–~至到]\s*(\d{1,2}:\d{2})", open_hours)
    out = []
    for s, e in pairs:
        sh, sm = map(int, s.split(":"))
        eh, em = map(int, e.split(":"))
        if max(sh, eh) > 23 or min(sm, em) > 59:
            continue
        out.append((dt.time(sh, sm), dt.time(eh, em)))
    return out or None


def check_budget(plan: TripPlan, brief: PlanningBrief, facts: dict[str, Poi]) -> bool:
    """全部已排 POI 票价总和 ≤ 预算。estimated_cost=None（无票价）视为无法证伪。"""
    if brief.budget is None:
        return True
    if plan.estimated_cost is None:
        return True
    return plan.estimated_cost <= brief.budget


def check_days(plan: TripPlan, brief: PlanningBrief, facts: dict[str, Poi]) -> bool:
    """天数对齐 + 每天至少 1 个非餐块（排了 3 天但不能有整天只有饭）。"""
    if brief.days and len(plan.days) != brief.days:
        return False
    return all(
        any(facts.get(b.poi_id, Poi).category != "restaurant"
            for b in d.blocks if b.poi_id in facts)
        for d in plan.days
    )


def check_closed(plan: TripPlan, brief: PlanningBrief, facts: dict[str, Poi]) -> bool:
    """每块 [start,end] ⊆ 某个确证营业区间。unverified 不拦。"""
    for day in plan.days:
        for b in day.blocks:
            poi = facts.get(b.poi_id)
            if poi is None:
                continue
            ivs = _intervals(poi.open_hours)
            if ivs is None:
                continue
            if not any(o <= b.start and b.end <= c for o, c in ivs):
                return False
    return True


def check_kid(plan: TripPlan, brief: PlanningBrief, facts: dict[str, Poi]) -> bool:
    """带娃：景点块无 bar 类目，亲子类目占比 ≥ 50%（餐厅不计入占比）。"""
    children = brief.party.children if brief.party else 0
    if not children:
        return True
    sights = [facts[b.poi_id] for d in plan.days for b in d.blocks
              if b.poi_id in facts and facts[b.poi_id].category != "restaurant"]
    if not sights:
        return True
    if any(p.category in _KID_BAD for p in sights):
        return False
    good = sum(1 for p in sights if p.category in _KID_GOOD)
    return good / len(sights) >= _KID_SHARE_MIN


CHECKS = [
    ("预算", check_budget),
    ("天数", check_days),
    ("闭馆", check_closed),
    ("儿童适宜", check_kid),
]


def evaluate(plan: TripPlan, brief: PlanningBrief, facts: dict[str, Poi]) -> list[str]:
    """返回违规约束名列表（空 = 全部满足）。"""
    return [name for name, fn in CHECKS if not fn(plan, brief, facts)]
