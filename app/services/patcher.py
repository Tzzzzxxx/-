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
from app.services.scheduler import (DAY_START_MIN, DINNER_TRIGGER_MIN,
                                   FALLBACK_TRAVEL_MIN, LUNCH_TRIGGER_MIN,
                                   STAY_MIN)

logger = logging.getLogger(__name__)

RouteFn = Callable[..., Awaitable[TravelLeg]]


class PatchError(ValueError):
    """指令听不懂 / 目标不存在 / 有歧义。信息面向用户，可直接展示。"""


class PatchOp(BaseModel):
    """分类结果。day/to_day 是 1-based 天序号；名称先存原文，apply 时再解析成 poi_id。

    slot / category 是 2026-11-16 补的：真机上"第二天中午换个餐厅"这种句子
    压根没提地名，只说时段和类别——只按名称解析必然失败，回"没说清要替换
    哪个地点"。这两个字段让"按位置找目标、按类别挑替补"成为可能。
    """
    op: Literal["remove", "replace", "move", "reorder", "budget_down"]
    day: int | None = None
    poi_name: str | None = None
    to_day: int | None = None
    to_before_name: str | None = None   # reorder：放到哪个点的前面/后面
    after: bool = False                 # reorder 方向：True = 放到锚点后面
    budget: float | None = None
    slot: str | None = None             # 早上|上午|中午|下午|傍晚|晚上
    category: str | None = None         # 用户原词的类别：餐厅|景点|博物馆|公园…


async def _amap_route(origin, dest, mode) -> TravelLeg:
    from app.tools.amap import route

    return await route(origin, dest, mode)


# ---- 指令分类：正则优先（确定性），LLM 兜底 ----

_RE_BUDGET = re.compile(r"预算[^。\n]{0,6}?(\d+(?:\.\d+)?)")
_RE_MOVE = re.compile(r"把\s*(.+?)\s*(?:移|挪|调)到第\s*([一二两三四五六七\d]+)\s*天")
_RE_REORDER = re.compile(
    r"把\s*(.+?)\s*(?:放到|排在|调到|移到)\s*(.+?)\s*(?:的)?(前面|之前|后面|之后)")
_RE_REPLACE = re.compile(r"(?:把\s*)?(.+?)\s*再?\s*(?:换成|换为|替换[成为]|改[成为])\s*(.+?)\s*$")
_RE_REMOVE_WITH_DAY = re.compile(
    r"第\s*([一二两三四五六七\d]+)\s*天[^。\n]*?再?(?:去掉|删掉|删除|移除|不要了?|划掉)\s*(.+?)\s*$")
_RE_REMOVE = re.compile(r"再?(?:去掉|删掉|删除|移除|不要了?|划掉)\s*(.+?)\s*$")
# "第二天中午换个餐厅" / "第二天换个博物馆" / "换家餐厅"：只说时段或类别，不点名。
# 2026-11-16 真机：这类句子原先只有 LLM 分类能接，LLM 给出 replace 但 poi_name
# 为空，apply 直接回"没说清要替换哪个地点"。改成能按 时段+类别 定位。
# 2026-12-21 真机：用户连着换，"第一天晚上再换个餐厅" 多了个"再"，正则不中
# 落到 LLM，LLM 抽成 day=null → 回"没说清要替换第几天"。动词前加可选的"再/又"。
_RE_REPLACE_SLOT = re.compile(
    r"(?:第\s*([一二两三四五六七\d]+)\s*天)?\s*(早上|上午|中午|下午|傍晚|晚上)?\s*(?:的)?\s*"
    r"(?:再|又)?\s*(?:换个|换一家|换家|换一个|换别的|改个|改一家)\s*(.+?)\s*$")

# 时段 → 分钟区间。只用于"在这一天里找哪个 block"，不参与排程。
_SLOT_WINDOW = {
    "早上": (6 * 60, 10 * 60 + 30),
    "上午": (8 * 60, 12 * 60),
    "中午": (11 * 60, 14 * 60 + 30),
    "下午": (13 * 60, 18 * 60),
    "傍晚": (16 * 60 + 30, 20 * 60),
    # 晚餐最早 16:30 就开吃：scheduler 的 DINNER_TRIGGER_MIN 是 16:30，
    # 排出来的晚餐块可能 16:40 开始；窗口起点必须跟着它，不然排出来的晚餐
    # 又不算"晚上"，重演"明明有餐厅说没有"。
    "晚上": (16 * 60 + 30, 23 * 60),
}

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
    if m := _RE_REPLACE_SLOT.search(t):
        return PatchOp(op="replace",
                       day=_parse_day(m.group(1)) if m.group(1) else None,
                       slot=m.group(2), category=_clean_name(m.group(3)))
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
    slot = str(raw.get("slot") or "").strip()
    return PatchOp(
        op=raw["op"],
        day=_parse_day(str(day)) if day else None,
        poi_name=_clean_name(str(raw.get("poi_name") or "")) or None,
        to_day=_parse_day(str(to_day)) if to_day else None,
        to_before_name=_clean_name(str(raw.get("to_before_name") or "")) or None,
        budget=float(raw["budget"]) if raw.get("budget") else None,
        slot=slot if slot in _SLOT_WINDOW else None,
        category=_clean_name(str(raw.get("category") or "")) or None,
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


# ---- 按「时段 + 类别」定位目标（用户不点名时的正路） ----

_CAT_RESTAURANT = ("餐厅", "饭店", "吃饭", "吃", "馆子", "小吃", "美食")
_CAT_LODGING = ("酒店", "住宿", "宾馆", "民宿")


def _cat_match(poi: Poi, kw: str) -> bool:
    """用户说的类别词能不能落到这个 POI 上。只读事实字段，不猜类别。"""
    k = (kw or "").strip()
    if not k:
        return False
    if any(w in k for w in _CAT_RESTAURANT):
        return poi.category == "restaurant"
    if any(w in k for w in _CAT_LODGING):
        return False                     # 住宿不进 block，调用方单独给提示
    if "博物馆" in k:
        return poi.category == "museum" or "博物馆" in poi.name
    if "公园" in k:
        return poi.category == "park" or "公园" in poi.name
    if "景点" in k or "景区" in k:
        return poi.category != "restaurant"
    return k in poi.name or k in (poi.type_label or "")


def _resolve_replace_target(plan: TripPlan, facts: dict[str, Poi], day: int | None,
                            slot: str | None, category: str | None,
                            what: str) -> tuple[int, int]:
    """定位"要换掉的是哪一块"。

    语义统一为：**类别 = 想换成什么，时段 = 换掉哪一块**。
    所以"第二天中午换个餐厅"里，餐厅是换来的东西，被换掉的是中午那一块；
    "第二天换个博物馆"没给时段，就找当天"还不是博物馆"的安排。

    优先级：时段窗口内且同类别 → 窗口内任意一块 → 全天不同类别的块。
    每级都要求唯一命中，多个就反问，一个都没有就说清"哪天哪段没有安排"。
    """
    if not day and not slot and not category:
        raise PatchError(f"没说清要{what}哪一天、哪一段，试试「第一天晚上换个餐厅」")
    if not day:
        raise PatchError(f"没说清要{what}第几天，试试「第二天中午换个餐厅」")
    di = day - 1
    if di < 0 or di >= len(plan.days):
        raise PatchError(f"没有第 {day} 天")
    if not slot and not category:
        raise PatchError(f"没说清要{what}哪一段安排，试试「第一天晚上换个餐厅」")
    if category and any(w in category for w in _CAT_LODGING):
        raise PatchError("住宿是按晚安排的，目前不支持按天换，可以说「第二晚住得便宜些」")

    blocks = plan.days[di].blocks
    if not blocks:
        raise PatchError(f"第{day}天还没有安排，换不了")

    def cat_of(b) -> bool:
        poi = facts.get(b.poi_id)
        return bool(poi and category and _cat_match(poi, category))

    scope = list(enumerate(blocks))
    if slot:
        lo, hi = _SLOT_WINDOW[slot]
        in_window = [(bi, b) for bi, b in scope if lo <= _tmin(b.start) <= hi]
        if in_window:
            scope = in_window
        else:
            # 2026-12-21 真机：第1天 15:00 就排完（没有晚餐块），或晚餐被重排压到
            # 15:54（见 _reflow_day），用户说「晚上换个餐厅」，窗口内一个 block
            # 都没有，旧逻辑直接回「没有安排餐厅」，可当天明明有餐厅。有同类
            # block 时退一步：只有一处就换它；多处就挑时间上离这个时段窗口最近
            # 的那一处（说"晚上"→ 当天较晚那家餐厅）。回复里由 _patch_summary
            # 说明换的是哪一段，避免看起来像换错。
            same_all = [(bi, b) for bi, b in scope if cat_of(b)]
            if len(same_all) == 1:
                scope = same_all
            elif same_all:
                def _gap(item: tuple[int, Block]) -> int:
                    t = _tmin(item[1].start)
                    return 0 if lo <= t <= hi else min(abs(t - lo), abs(t - hi))

                scope = [min(same_all, key=_gap)]
            else:
                # 把当天已有安排一起说出来，用户才知道"晚上"在这份行程里对应几点
                have = "、".join(
                    f"{facts[b.poi_id].name}{b.start.strftime('%H:%M')}"
                    for b in blocks if b.poi_id in facts)
                raise PatchError(
                    f"第{day}天{slot}没有安排{category or '这一段'}，换不了"
                    f"（{slot}窗口 {lo // 60}:{lo % 60:02d}–{hi // 60}:{hi % 60:02d}；"
                    f"当天安排：{have or '无'}）")

    # ① 窗口/全天里已经是目标类别的（"中午那顿餐厅"→ 就是它）
    same = [(bi, b) for bi, b in scope if cat_of(b)]
    # ② 还不是目标类别、也不是餐饮的（"换个博物馆"→ 换掉一个景点）
    other: list[tuple[int, Block]] = []
    for bi, b in scope:
        poi = facts.get(b.poi_id)
        if poi is None or cat_of(b) or poi.category == "restaurant":
            continue
        other.append((bi, b))

    for pool in (same, other, scope):
        if len(pool) == 1:
            return di, pool[0][0]
        if len(pool) > 1:
            names = "、".join(facts[b.poi_id].name for _, b in pool
                             if b.poi_id in facts)
            raise PatchError(f"第{day}天{slot or ''}有多个安排（{names}），要换哪一个？")
    raise PatchError(f"第{day}天{slot or ''}没有{category or '可换的安排'}，换不了")


def _pick_replacement(facts: dict[str, Poi], plan: TripPlan,
                      match: "Callable[[Poi], bool]", exclude_id: str,
                      what: str) -> Poi:
    """从候选池里挑一个同类替补：不重复已排的点，评分高的优先。
    池子空了就直接说没有，不硬塞一个不相关的点。"""
    used = {b.poi_id for d in plan.days for b in d.blocks}
    # retired = 之前换掉/删掉的点。不排除它们的话，旧点一离开行程就重新进候选，
    # 而它往往评分最高，下一轮又把它选回来 → 在两点之间无限来回切。
    retired = set(plan.retired_poi_ids)
    pool = [p for p in facts.values()
            if p.poi_id != exclude_id and p.poi_id not in used
            and p.poi_id not in retired and match(p)]
    if not pool:
        raise PatchError(f"候选里没有别的{what}可换（已排/换过的不会重复用，没有更多可选了）")
    pool.sort(key=lambda p: (-(p.rating or 0), p.price_avg is None))
    return pool[0]


# ---- 时间轴重排：受影响的天保留 block 顺序与停留时长，只重算路径与起止时间 ----

def _dur_min(b: Block) -> int:
    """block 的停留时长（分钟）。end-start（行程不会跨午夜）。"""
    return (b.end.hour * 60 + b.end.minute) - (b.start.hour * 60 + b.start.minute)


async def _reflow_day(day, facts: dict[str, Poi], mode: str,
                      route_fn: RouteFn) -> None:
    """就地重排一天：cursor 从 09:00 推进，相邻 leg 重算，停留时长不变。
    路径失败降级为保守估计（同 scheduler 口径），不阻塞。

    2026-12-21：餐厅块按"重排前是午饭还是晚饭"保留饭点下限。旧版从 09:00
    一路硬推，把 16:58 的晚餐压成 15:54（前面等饭点的空档被吞掉），之后
    "晚上换个餐厅"就对不上任何时段窗口，被当成"晚上没安排"。
    """
    cursor = DAY_START_MIN
    prev_loc: tuple[float, float] | None = None
    # 先认出当天哪顿是晚餐：两家餐厅时后一家是晚餐；只有一家且原本在 16:30
    # 之后开吃也算晚餐。午饭保 11:30 下限，晚饭保 16:30 下限。
    rest_idxs = [i for i, b in enumerate(day.blocks)
                 if facts.get(b.poi_id) is not None
                 and facts[b.poi_id].category == "restaurant"]
    dinner_idx = (rest_idxs[-1] if len(rest_idxs) >= 2 else
                  (rest_idxs[0] if rest_idxs
                   and _tmin(day.blocks[rest_idxs[0]].start) >= DINNER_TRIGGER_MIN
                   else None))
    for idx, b in enumerate(day.blocks):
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
        if idx in rest_idxs:
            floor = DINNER_TRIGGER_MIN if idx == dinner_idx else LUNCH_TRIGGER_MIN
            start = max(start, floor)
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
        old_id = new_plan.days[di].blocks[bi].poi_id
        del new_plan.days[di].blocks[bi]
        if old_id not in new_plan.retired_poi_ids:
            new_plan.retired_poi_ids.append(old_id)
        await _reflow_day(new_plan.days[di], facts, mode, route_fn)
        _recost(new_plan, facts)
        return new_plan

    if op.op == "replace":
        # 三条路：点了名 → 按名字找；只说时段/类别 → 按位置找；
        # 点了名但没说换成什么 → 同类里挑一个评分最高的（"把XX换掉"）
        if op.poi_name:
            di, bi = _resolve_block(new_plan, facts, op.poi_name, op.day, "替换")
            old_poi = facts.get(new_plan.days[di].blocks[bi].poi_id)
            if op.to_before_name:
                new_poi = _resolve_poi_by_name(facts, op.to_before_name)
            else:
                same_cat = old_poi.category if old_poi else "other"
                new_poi = _pick_replacement(
                    facts, new_plan,
                    lambda p, c=same_cat: p.category == c,
                    new_plan.days[di].blocks[bi].poi_id, "同类地点")
        else:
            di, bi = _resolve_replace_target(new_plan, facts, op.day, op.slot,
                                             op.category, "替换")
            old = new_plan.days[di].blocks[bi]
            old_poi = facts.get(old.poi_id)
            if op.category:
                kw = op.category
                new_poi = _pick_replacement(
                    facts, new_plan, lambda p, k=kw: _cat_match(p, k),
                    old.poi_id, kw)
            else:
                # 只给了时段没给类别（"第二天中午换一个"）→ 同类替换
                c = old_poi.category if old_poi else "other"
                new_poi = _pick_replacement(
                    facts, new_plan, lambda p, cat=c: p.category == cat,
                    old.poi_id, "同类地点")
        block = new_plan.days[di].blocks[bi]
        old_id = block.poi_id
        if old_id != new_poi.poi_id and old_id not in new_plan.retired_poi_ids:
            new_plan.retired_poi_ids.append(old_id)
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
