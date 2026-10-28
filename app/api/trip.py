# 行程端点（设计文档 §7）：查行程（POI 展开 + 派生标签）+ 结构化修改 + POI 详情
#
# patch 端点直接收结构化 op（前端按钮场景），不走正则/LLM 分类——
# "去掉这个"按钮的参数前端全都知道，让模型分类是浪费且不可靠。

import logging

from fastapi import APIRouter, HTTPException

from app.services.fare import plan_transport_cost
from app.services.labels import plan_labels
from app.services.patcher import PatchError, PatchOp, apply_patch
from app.store.sessions import GLOBAL_POIS, get_session

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api")


def _facts(session) -> dict:
    """事实层查找表：优先本会话的候选，兜底全局索引。"""
    facts = {p.poi_id: p for p in session.candidates}
    facts.update(GLOBAL_POIS)
    return facts


def _trip_payload(session) -> dict:
    """TripPlan + POI 展开 + 派生标签。前端拿到就能渲染，不用再逐个查 POI。"""
    plan = session.plan
    facts = _facts(session)
    # 已排入的 + 落选的都要展开：落选解释是核心特性，前端要能显示"为什么没选它"
    pids = {b.poi_id for d in plan.days for b in d.blocks}
    pids |= {a.poi_id for a in plan.alternates}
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


@router.get("/poi/{poi_id}")
def get_poi(poi_id: str):
    poi = GLOBAL_POIS.get(poi_id)
    if poi is None:
        raise HTTPException(status_code=404, detail="POI 不在缓存中（未采集过）")
    return poi.model_dump(mode="json")
