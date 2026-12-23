# 行程端点（设计文档 §7）：查行程（POI 展开 + 派生标签）+ 结构化修改 + POI 详情
#
# patch 端点直接收结构化 op（前端按钮场景），不走正则/LLM 分类——
# "去掉这个"按钮的参数前端全都知道，让模型分类是浪费且不可靠。

import logging
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.services.fare import plan_transport_cost
from app.services.labels import plan_labels
from app.services.patcher import PatchError, PatchOp, apply_patch
from app.store.sessions import GLOBAL_POIS, get_session

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api")


class LodgingPriceBody(BaseModel):
    """某晚房价写入。day 是 1-based 天序号；source 决定写法：
    - user（默认）：price 为"元/晚/间"，None 表示清除该晚房价（回到待核实）；
    - estimate：按城市等级 × 酒店档位取参考中位价（估算，非实时报价），忽略 price。
    """
    day: int
    price: float | None = None
    source: Literal["user", "estimate"] = "user"


class IntercityPriceBody(BaseModel):
    """大交通票价（整单往返总价，不乘人数）。None 表示清除、回到"未报价格"。"""
    price: float | None = None


def _facts(session) -> dict:
    """事实层查找表：优先本会话的候选，兜底全局索引。

    酒店不在 candidates 里（它不参与排序排程），单独存在 gather_meta["lodgings"]，
    但前端要按 lodging_poi_id 回查它的名字/价格，所以这里一并合并。
    """
    facts = {p.poi_id: p for p in session.candidates}
    facts.update(GLOBAL_POIS)
    facts.update(session.gather_meta.get("lodgings") or {})
    return facts


def _trip_payload(session) -> dict:
    """TripPlan + POI 展开 + 派生标签。前端拿到就能渲染，不用再逐个查 POI。"""
    plan = session.plan
    facts = _facts(session)
    # 已排入的 + 落选的都要展开：落选解释是核心特性，前端要能显示"为什么没选它"
    pids = {b.poi_id for d in plan.days for b in d.blocks}
    pids |= {a.poi_id for a in plan.alternates}
    pids |= {d.lodging_poi_id for d in plan.days if d.lodging_poi_id}   # 每晚住的酒店
    pois = {pid: facts[pid].model_dump(mode="json")
            for pid in pids if pid in facts}
    return {
        "plan": plan.model_dump(mode="json"),
        "pois": pois,
        "labels": plan_labels(plan, facts),
        # 交通费是规则估算（高德不返回票价），前端必须标注"估算"
        "transport_cost": plan_transport_cost(plan),
    }


@router.get("/trip/{session_id}")
def get_trip(session_id: str):
    try:
        session = get_session(session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="会话不存在")
    if session.plan is None:
        raise HTTPException(status_code=404, detail="该会话还没有行程，先聊出一版")
    return _trip_payload(session)


@router.post("/trip/{session_id}/patch")
async def patch_trip(session_id: str, op: PatchOp):
    try:
        session = get_session(session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="会话不存在")
    if session.plan is None:
        raise HTTPException(status_code=404, detail="该会话还没有行程，没东西可改")
    try:
        # apply_patch 返回新对象、不动入参——成功后才写回会话，失败即无副作用
        session.plan = await apply_patch(session.plan, op, _facts(session))
    except PatchError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return _trip_payload(session)


@router.post("/trip/{session_id}/lodging-price")
def set_lodging_price(session_id: str, body: LodgingPriceBody):
    """写入某晚酒店房价并即时重算住宿合计与预算。

    高德不返回房价，所以房价只有两种来源：用户手填（source=user），
    或用户主动选择参考价估算（source=estimate，见 services/hotel_estimate.py）。
    估算不是报价，前端会标「估算」；手填随时覆盖。两者都按
    "每间夜价 × 房间数 × 晚数" 计入总价（口径见 services/budget.py）。
    """
    try:
        session = get_session(session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="会话不存在")
    plan = session.plan
    if plan is None:
        raise HTTPException(status_code=404, detail="该会话还没有行程，先聊出一版")
    if body.day < 1 or body.day > len(plan.days):
        raise HTTPException(status_code=422, detail=f"没有第 {body.day} 天")
    day = plan.days[body.day - 1]
    if not day.lodging_poi_id:
        raise HTTPException(status_code=422,
                            detail=f"第{body.day}天没有安排住宿，填不了房价")
    facts = _facts(session)
    hotel = facts.get(day.lodging_poi_id)
    if hotel is None:
        raise HTTPException(status_code=422, detail="找不到当晚酒店的事实记录")

    if body.source == "estimate":
        from app.services.hotel_estimate import estimate_hotel_price
        est = estimate_hotel_price(plan.brief_snapshot.city, hotel)
        updated = hotel.model_copy(update={"price_avg": est["price"],
                                           "price_source": "estimate"})
    elif body.price is not None:
        if body.price <= 0 or body.price > 100000:
            raise HTTPException(status_code=422,
                                detail="房价请给一个合理的正数（元/晚/间）")
        updated = hotel.model_copy(update={"price_avg": round(float(body.price), 2),
                                           "price_source": "user"})
    else:
        # 清除手填/估算价：回到"房价需核实"，住宿缺口重新出现在 excluded
        updated = hotel.model_copy(update={"price_avg": None,
                                           "price_source": None})

    # 写回本会话酒店池 + 全局索引：前端两处都从这里回查酒店名/价
    lodgings = dict(session.gather_meta.get("lodgings") or {})
    lodgings[updated.poi_id] = updated
    session.gather_meta = {**session.gather_meta, "lodgings": lodgings}
    GLOBAL_POIS[updated.poi_id] = updated

    # 重算住宿合计：每个有住宿的晚上，有价就 × 房间数，没价就记一晚缺口
    from app.services.budget import restate_lodging
    from app.services.lodging import rooms_of

    rooms = rooms_of(plan.brief_snapshot.party)
    lodging_total = 0.0
    priced = nights = 0
    for d in plan.days:
        if not d.lodging_poi_id:
            continue
        nights += 1
        p = lodgings.get(d.lodging_poi_id)
        if p is not None and p.price_avg is not None:
            lodging_total += p.price_avg * rooms
            priced += 1
    if plan.cost is not None:
        new_cost = restate_lodging(
            plan.cost,
            lodging_total=round(lodging_total, 2) if priced else None,
            unpriced_nights=nights - priced if priced else 0)
        plan.cost = new_cost
        plan.estimated_cost = new_cost.total
    return _trip_payload(session)


@router.post("/trip/{session_id}/intercity-price")
def set_intercity_price(session_id: str, body: IntercityPriceBody):
    """写入/清除大交通票价并重算预算。

    高德/12306 没有开放票价接口，票价只有用户查到后填报或对话里口述
    （"高铁票1200"，走 nodes._apply_intercity_price，共用 restate_intercity）。
    大交通是整单往返总价，不乘人数；清除时若确实从外地来，恢复
    "大交通（未报价格）"缺口，避免预算余量虚高。
    """
    try:
        session = get_session(session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="会话不存在")
    plan = session.plan
    if plan is None:
        raise HTTPException(status_code=404, detail="该会话还没有行程，先聊出一版")
    price = body.price
    if price is not None and (price <= 0 or price > 100000):
        raise HTTPException(status_code=422,
                            detail="票价请给一个合理的正数（元，整单总价）")

    plan.brief_snapshot = plan.brief_snapshot.model_copy(
        update={"intercity_cost": price})
    session.brief = session.brief.model_copy(update={"intercity_cost": price})
    if plan.cost is not None:
        from app.services.budget import restate_intercity

        bs = plan.brief_snapshot
        unpriced = price is None and (bs.intercity is not None or bs.origin is not None)
        new_cost = restate_intercity(plan.cost, intercity_cost=price,
                                     unpriced=unpriced)
        plan.cost = new_cost
        plan.estimated_cost = new_cost.total
    return _trip_payload(session)


@router.get("/poi/{poi_id}")
def get_poi(poi_id: str):
    poi = GLOBAL_POIS.get(poi_id)
    if poi is None:
        raise HTTPException(status_code=404, detail="POI 不在缓存中（未采集过）")
    return poi.model_dump(mode="json")
