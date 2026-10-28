# 增量修改（设计文档 §5.4）：
#   remove/replace/move/reorder 是结构化 patch——只动受影响的天，
#   其余天的 block 与 reason 逐字节不变；version += 1，旧版本交给调用方留存。
#   budget_down 是唯一要全量重排的，不在本模块重排（节点层改 brief 后重跑排程）。
#
# 指令识别：先正则（确定性、零成本），不中再走 LLM 分类（mock 模式返回空 → 报"没听懂"）。
# 路径重算：route_fn 注入（同 scheduler 的可测试性设计），默认真实高德。

from __future__ import annotations

import logging
import re
from typing import Awaitable, Callable, Literal

from pydantic import BaseModel

from app.models.facts import Poi
from app.models.plan import Block, TravelLeg, TripPlan
from app.services.scheduler import DAY_START_MIN, FALLBACK_TRAVEL_MIN, STAY_MIN

logger = logging.getLogger(__name__)

RouteFn = Callable[..., Awaitable[TravelLeg]]


class PatchError(ValueError):
    """指令听不懂 / 目标不存在 / 有歧义。信息面向用户，可直接展示。"""


class PatchOp(BaseModel):
    """分类结果。day/to_day 是 1-based 天序号；名称先存原文，apply 时再解析成 poi_id。"""
    op: Literal["remove", "replace", "move", "reorder", "budget_down"]
    day: int | None = None
    poi_name: str | None = None
    to_day: int | None = None
    to_before_name: str | None = None   # reorder：放到哪个点的前面/后面
    after: bool = False                 # reorder 方向：True = 放到锚点后面
    budget: float | None = None


async def _amap_route(origin, dest, mode) -> TravelLeg:
    from app.tools.amap import route

    return await route(origin, dest, mode)


# ---- 指令分类：正则优先（确定性），LLM 兜底 ----

_RE_BUDGET = re.compile(r"预算[^。\n]{0,6}?(\d+(?:\.\d+)?)")
_RE_MOVE = re.compile(r"把\s*(.+?)\s*(?:移|挪|调)到第\s*([一二两三四五六七\d]+)\s*天")
_RE_REORDER = re.compile(
    r"把\s*(.+?)\s*(?:放到|排在|调到|移到)\s*(.+?)\s*(?:的)?(前面|之前|后面|之后)")
_RE_REPLACE = re.compile(r"(?:把\s*)?(.+?)\s*(?:换成|换为|替换[成为]|改[成为])\s*(.+?)\s*$")
_RE_REMOVE_WITH_DAY = re.compile(
    r"第\s*([一二两三四五六七\d]+)\s*天[^。\n]*?(?:去掉|删掉|删除|移除|不要了?|划掉)\s*(.+?)\s*$")
_RE_REMOVE = re.compile(r"(?:去掉|删掉|删除|移除|不要了?|划掉)\s*(.+?)\s*$")

_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7}


def _parse_day(s: str) -> int:
    """「第二天」/「第2天」→ 2。超范围交给 apply 的天数校验。"""
    s = s.strip()
    return _CN_NUM.get(s) or (int(s) if s.isdigit() else 0)


_NOISE = ("这个", "那个", "把", "吧", "呢", "，", "。", " ")


def _clean_name(s: str) -> str:
    for w in _NOISE:
        s = s.replace(w, "")
    return s.strip()


def classify_regex(text: str) -> PatchOp | None:
    """正则分类。单条指令假设——一句话同时改两处不支持（返回第一个命中的）。"""
    t = text.strip()
    if m := _RE_BUDGET.search(t):
        return PatchOp(op="budget_down", budget=float(m.group(1)))
    if m := _RE_MOVE.search(t):
        return PatchOp(op="move", poi_name=_clean_name(m.group(1)),
                       to_day=_parse_day(m.group(2)))
    if m := _RE_REORDER.search(t):
        return PatchOp(op="reorder", poi_name=_clean_name(m.group(1)),
                       to_before_name=_clean_name(m.group(2)),
                       after=("后" in m.group(3)))
    if m := _RE_REPLACE.search(t):
        return PatchOp(op="replace", poi_name=_clean_name(m.group(1)),
                       to_before_name=_clean_name(m.group(2)))
    if m := _RE_REMOVE_WITH_DAY.search(t):
        return PatchOp(op="remove", day=_parse_day(m.group(1)),
                       poi_name=_clean_name(m.group(2)))
    if m := _RE_REMOVE.search(t):
        return PatchOp(op="remove", poi_name=_clean_name(m.group(1)))
    return None


async def classify_patch(text: str, facts: dict[str, Poi]) -> PatchOp:
    """正则不中 → LLM 分类（§5.4）。两路都不中 → PatchError。"""
    op = classify_regex(text)
    if op is not None:
        return op
    from app.graph.prompts import PATCH_CLASSIFY_SYSTEM
    from app.llm import LLMError, chat_json

    try:
        raw = await chat_json(PATCH_CLASSIFY_SYSTEM, text)
    except LLMError as e:
        raise PatchError(f"没听懂这条修改指令（{e}）。试试「第二天去掉XX」「把XX移到第3天」") from e
    if raw.get("op") not in ("remove", "replace", "move", "reorder", "budget_down"):
        raise PatchError("没听懂这条修改指令。试试「第二天去掉XX」「把XX移到第3天」")
    day = raw.get("day")
    to_day = raw.get("to_day")
    return PatchOp(
        op=raw["op"],
        day=_parse_day(str(day)) if day else None,
        poi_name=_clean_name(str(raw.get("poi_name") or "")) or None,
        to_day=_parse_day(str(to_day)) if to_day else None,
        to_before_name=_clean_name(str(raw.get("to_before_name") or "")) or None,
        budget=float(raw["budget"]) if raw.get("budget") else None,
    )


# ---- 目标解析：名称 → (day_idx, block_idx)，要求唯一匹配 ----

def _resolve_block(plan: TripPlan, facts: dict[str, Poi],
                   name: str | None, day: int | None,
                   what: str) -> tuple[int, int]:
    """按名称子串在 facts 里匹配 block 的 POI。day 给定就只在该天找。
    匹配 0 个或多个都报 PatchError（宁可多问，不可改错）。"""
    if not name:
        raise PatchError(f"没说清要{what}哪个地点")
    hits: list[tuple[int, int, str]] = []
    day_indices = [day - 1] if day else range(len(plan.days))
    for di in day_indices:
        if di < 0 or di >= len(plan.days):
            raise PatchError(f"没有第 {day} 天")
        for bi, b in enumerate(plan.days[di].blocks):
            poi = facts.get(b.poi_id)
            if poi and (name in poi.name or name == b.poi_id):
                hits.append((di, bi, poi.name))
    if not hits:
        raise PatchError(f"行程里没找到「{name}」")
    if len(hits) > 1:
        names = "、".join(sorted({h[2] for h in hits}))
        raise PatchError(f"「{name}」匹配到多个地点（{names}），请说具体些")
    return hits[0][0], hits[0][1]


# ---- 时间轴重排：受影响的天保留 block 顺序与停留时长，只重算路径与起止时间 ----

def _dur_min(b: Block) -> int:
    """block 的停留时长（分钟）。end-start（行程不会跨午夜）。"""
    return (b.end.hour * 60 + b.end.minute) - (b.start.hour * 60 + b.start.minute)


async def _reflow_day(day, facts: dict[str, Poi], mode: str,
                      route_fn: RouteFn) -> None:
    """就地重排一天：cursor 从 09:00 推进，相邻 leg 重算，停留时长不变。
    路径失败降级为保守估计（同 scheduler 口径），不阻塞。"""
    cursor = DAY_START_MIN
    prev_loc: tuple[float, float] | None = None
    for b in day.blocks:
        dur = _dur_min(b)
        loc = facts[b.poi_id].location
        if prev_loc is None:
            b.travel_from_prev = None
            travel = 0
        else:
            try:
                leg = await route_fn(prev_loc, loc, mode)
                minutes = leg.minutes if leg.minutes is not None else FALLBACK_TRAVEL_MIN
            except Exception as e:  # noqa: BLE001 — 路径不可用 ≠ 行程失败
                logger.warning("[patcher] 路径失败降级: %s", e)
                leg = TravelLeg(mode=mode, minutes=None, distance_m=None)
                minutes = FALLBACK_TRAVEL_MIN
            b.travel_from_prev = leg
            travel = minutes
        start = cursor + travel
        b.start = _to_time(start)
        b.end = _to_time(start + dur)
        cursor = start + dur
        prev_loc = loc
    day.warnings = []  # 旧时间轴的警告（"未能安排午餐"等）随重排作废


def _to_time(minutes: int):
    import datetime as dt
    return dt.time(minutes // 60 % 24, minutes % 60)


def _recost(plan: TripPlan, facts: dict[str, Poi]) -> None:
    """结构变了，预计费用重算（只统计有 price_avg 的点；全缺 → None）。"""
    prices = [facts[b.poi_id].price_avg
              for d in plan.days for b in d.blocks
              if b.poi_id in facts and facts[b.poi_id].price_avg is not None]
    plan.estimated_cost = sum(prices) if prices else None


async def apply_patch(plan: TripPlan, op: PatchOp, facts: dict[str, Poi],
                      route_fn: RouteFn | None = None) -> TripPlan:
    """执行结构化 patch。返回新 TripPlan（version+1），入参 plan 不动。"""
    route_fn = route_fn or _amap_route
    mode = plan.brief_snapshot.transport or "walk"
    new_plan = plan.model_copy(deep=True)
    new_plan.version = plan.version + 1

    if op.op == "remove":
        di, bi = _resolve_block(new_plan, facts, op.poi_name, op.day, "去掉")
        del new_plan.days[di].blocks[bi]
        await _reflow_day(new_plan.days[di], facts, mode, route_fn)
        _recost(new_plan, facts)
        return new_plan

    if op.op == "replace":
        di, bi = _resolve_block(new_plan, facts, op.poi_name, op.day, "替换")
        new_poi = _resolve_poi_by_name(facts, op.to_before_name or "")
        block = new_plan.days[di].blocks[bi]
        block.poi_id = new_poi.poi_id
        block.reason = ""  # 理由清空，compose 只重写这一块（§5.4 文案不漂移）
        dur = STAY_MIN.get(new_poi.category, 60)
        block.end = _to_time(_tmin(block.start) + dur)
        await _reflow_day(new_plan.days[di], facts, mode, route_fn)
        _recost(new_plan, facts)
        return new_plan

    if op.op == "move":
        di, bi = _resolve_block(new_plan, facts, op.poi_name, op.day, "移动")
        if not op.to_day:
            raise PatchError("没说要移到第几天")
        if op.to_day - 1 == di:
            raise PatchError("要移到的就是它所在的这一天")
        if op.to_day < 1 or op.to_day > len(new_plan.days):
            raise PatchError(f"没有第 {op.to_day} 天")
        block = new_plan.days[di].blocks.pop(bi)
        new_plan.days[op.to_day - 1].blocks.append(block)
        await _reflow_day(new_plan.days[di], facts, mode, route_fn)
        await _reflow_day(new_plan.days[op.to_day - 1], facts, mode, route_fn)
        _recost(new_plan, facts)
        return new_plan

    if op.op == "reorder":
        di, bi = _resolve_block(new_plan, facts, op.poi_name, op.day, "调整")
        blocks = new_plan.days[di].blocks
        moved = blocks.pop(bi)
        # 锚点在被调点所在天里找（pop 之后重新解析，索引才准）；
        # 锚点必须同一天——跨天调整是 move 的语义，不混
        try:
            _, ai = _resolve_block(new_plan, facts, op.to_before_name, di + 1, "排序锚点")
        except PatchError:
            blocks.insert(bi, moved)  # 失败回滚，保持 plan 可用
            raise
        insert_at = ai + 1 if op.after else ai
        blocks.insert(insert_at, moved)
        await _reflow_day(new_plan.days[di], facts, mode, route_fn)
        return new_plan

    raise PatchError(f"unsupported op: {op.op}")  # budget_down 由节点层全量重排


def _tmin(t) -> int:
    return t.hour * 60 + t.minute


def _resolve_poi_by_name(facts: dict[str, Poi], name: str) -> Poi:
    """在事实层按名称子串找 POI（replace 的新点 / 未实现时抛错）。"""
    if not name:
        raise PatchError("没说要换成哪个地点")
    hits = [p for p in facts.values() if name in p.name]
    if not hits:
        raise PatchError(f"候选里没有「{name}」，换不了")
    if len(hits) > 1:
        names = "、".join(sorted(p.name for p in hits))
        raise PatchError(f"「{name}」匹配到多个地点（{names}），请说具体些")
    return hits[0]
