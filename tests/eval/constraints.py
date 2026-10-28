# 约束满足率检查器（DESIGN §11：预算/天数/闭馆/儿童适宜 4 项）
#
# 口径说明（面试可能被问）：
# - 单票超预算、闭馆重叠这类硬约束已被 ranker 硬过滤拦截，
#   这里检查的是"过滤之后仍可能被违反"的部分：
#   预算=头部均值，闭馆=unverified 之外的确证重叠兜底，儿童适宜=头部类目占比
# - "头部" = ranked 前 days*3+2 个：排程器每天取约 3 个景点，+2 余量
# - 检查器独立于 ranker 实现，不 import ranker 内部函数——审计不信任被审计方

import datetime as dt
import re

from app.models.brief import PlanningBrief
from app.models.facts import Weather
from app.services.ranker import RankResult

PLAN_START = dt.time(9, 0)
PLAN_END = dt.time(21, 0)
_KID_GOOD = {"museum", "park"}
_KID_BAD = {"bar", "club", "ktv"}
_KID_SHARE_MIN = 0.5   # 带娃时头部里亲子类目占比下限


def _top(result: RankResult, brief: PlanningBrief) -> list:
    k = (brief.days or 1) * 3 + 2
    return result.ranked[:k]


def _intervals(open_hours: str) -> list[tuple[dt.time, dt.time]] | None:
    """与 ranker 相同口径的营业时间解析（独立实现，防止 ranker 改坏后检查失明）。"""
    pairs = re.findall(r"(\d{1,2}:\d{2})\s*[-–~至到]\s*(\d{1,2}:\d{2})", open_hours)
    out = []
    for s, e in pairs:
        sh, sm = map(int, s.split(":"))
        eh, em = map(int, e.split(":"))
        if max(sh, eh) > 23 or min(sm, em) > 59:
            continue
        out.append((dt.time(sh, sm), dt.time(eh, em)))
    return out or None


def check_budget(result: RankResult, brief: PlanningBrief) -> bool:
    """头部人均均值 ≤ 日均预算（无预算 / 头部无票价 → 视为满足）。"""
    if brief.budget is None:
        return True
    days = brief.days if brief.days and brief.days > 0 else 1
    prices = [p.price_avg for p in _top(result, brief) if p.price_avg is not None]
    if not prices:
        return True
    return sum(prices) / len(prices) <= brief.budget / days


def check_capacity(result: RankResult, brief: PlanningBrief) -> bool:
    """非餐厅候选池要能填满 days*3 个景点位。"""
    need = (brief.days or 1) * 3
    have = sum(1 for p in result.ranked if p.category != "restaurant")
    return have >= need


def check_closed(result: RankResult, brief: PlanningBrief) -> bool:
    """头部里不许有'明确知道与计划时段不重叠'的 POI（unverified 不算违规）。"""
    for p in _top(result, brief):
        if not p.open_hours:
            continue
        intervals = _intervals(p.open_hours)
        if intervals is None:
            continue
        for start, end in intervals:
            if not (end <= PLAN_START or start >= PLAN_END):
                break
        else:
            return False  # 所有区间都与计划时段不重叠 → 闭馆违规
    return True


def check_kid(result: RankResult, brief: PlanningBrief) -> bool:
    """带娃时：头部无 bar 类目，且亲子类目占比 ≥ 50%。不带娃自动满足。"""
    children = brief.party.children if brief.party else 0
    if not children:
        return True
    top = _top(result, brief)
    if any(p.category in _KID_BAD for p in top):
        return False
    good = sum(1 for p in top if p.category in _KID_GOOD)
    return good / len(top) >= _KID_SHARE_MIN


CHECKS = [
    ("预算", check_budget),
    ("天数", check_capacity),
    ("闭馆", check_closed),
    ("儿童适宜", check_kid),
]


def evaluate(result: RankResult, brief: PlanningBrief) -> list[str]:
    """返回违规约束名列表（空 = 全部满足）。"""
    return [name for name, fn in CHECKS if not fn(result, brief)]
