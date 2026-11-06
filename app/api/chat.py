# SSE 聊天端点（设计文档 §7）：/api/session + /api/chat
#
# SSE 事件协议（§7.1）：stage / delta / plan / warn / done
# 事件从 LangGraph 的 stream_mode="updates" 派生：每个节点跑完产出一次 update，
# 映射成对应 SSE 事件——不往节点里塞 SSE 代码，图的职责保持干净。
#
# 坑（TASKS M3-1 点名）：StreamingResponse 必须设 media_type="text/event-stream"，
# 且加 X-Accel-Buffering: no 防代理缓冲——中间任何一层缓冲都会让事件变成"最后一起到"。

import json
import logging

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from langchain_core.messages import HumanMessage
from pydantic import BaseModel

from app.graph.build import build_graph
from app.services.fare import plan_transport_cost
from app.store.sessions import GLOBAL_POIS, Session, create_session, get_session

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api")


class ChatRequest(BaseModel):
    session_id: str
    message: str


def _sse(event: str, data: dict) -> str:
    """一条 SSE 帧。data 不换行（json.dumps 默认无换行），帧尾空行是协议要求。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/session")
def create() -> dict:
    session = create_session()
    return {"session_id": session.session_id}


# 节点名 → SSE stage 事件。映射表显式列出，新节点接入时漏映射会立刻可见。
_STAGE_EVENTS = {
    "classify_intent": None,  # 分类是路由内部动作，对用户静默
    "chitchat_reply": None,   # 寒暄回复走 messages → delta
    "extract_brief": lambda out: ("stage", {"stage": "extract", "detail": "理解需求中"}),
    "recall_memory": lambda out: ("stage", {"stage": "memory", "detail": "回忆历史偏好"}),
    "ask_missing": None,   # 它的追问文本走 messages → delta
    "gather_facts": lambda out: (
        "stage", {"stage": "gather",
                  "detail": f"事实采集完成，命中 {len(out.get('candidates', []))} 个候选"}),
    "rank_and_plan": lambda out: ("stage", {"stage": "plan", "detail": "排序与排程完成"}),
    "patch_plan": lambda out: (
        "stage", {"stage": "modify",
                  "detail": f"已修改，现在是 v{out['plan'].version}"
                            if out.get("plan") else "修改完成"}),
    "compose": None,       # 组合逻辑特殊（delta + plan 两个事件），单独处理
    "explain": None,       # 讲解节点的文本走 messages → delta
    "search_reply": None,  # 查询介绍节点的文本走 messages → delta
    "remember": None,      # 静默节点
}


def _entry_stage(session: Session) -> str:
    """入口分流依据：已有完整 plan → 后续消息按增量修改处理；
    没有 plan（首轮或追问中）→ 继续新生成流程（brief 在 session 里累积）。"""
    return "modify" if session.plan is not None else "new"


@router.post("/chat")
async def chat(req: ChatRequest):
    try:
        session = get_session(req.session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="会话不存在，先 POST /api/session")

    async def stream():
        session.messages.append(HumanMessage(content=req.message))
        graph_input = {
            "messages": session.messages,
            "brief": session.brief,
            "candidates": session.candidates,
            "plan": session.plan,
            "memory_hits": [],
            "stage": _entry_stage(session),
            "errors": [],
            "gather_meta": session.gather_meta,
            "asked_extras": session.asked_extras,
            "sources": session.sources,
        }
        graph = build_graph()
        latest: dict | None = None

        # updates：节点级增量（用来发事件）；values：每步全量状态（最后一步拿来落库）
        async for mode, payload in graph.astream(graph_input,
                                                 stream_mode=["updates", "values"]):
            if mode == "values":
                latest = payload
                continue
            for node, out in payload.items():
                out = out or {}  # 返回空 dict 的节点（如 remember）在 updates 里是 None
                mapper = _STAGE_EVENTS.get(node)
                if mapper is not None:
                    event, data = mapper(out)
                    yield _sse(event, data)
                if node == "compose":
                    plan = out.get("plan")
                    if plan is not None:
                        # 聊天流只发一行情报（天数/安排数/花费），逐块理由在
                        # 行程卡里——之前把每个 block 的 reason 全量倒进对话，
                        # 14 条"4.6分，就近解决用餐"刷屏且毫无信息量
                        n_blocks = sum(len(d.blocks) for d in plan.days)
                        cost = f"¥{plan.estimated_cost:.0f}" if plan.estimated_cost else "—"
                        yield _sse("delta", {"text":
                            f"行程已生成/更新至 v{plan.version}：{len(plan.days)} 天 · "
                            f"{n_blocks} 个安排 · 预计 {cost}（门票+餐饮）。"
                            "逐时段安排和每个地点的推荐理由看右侧行程卡。"})
                        yield _sse("plan", {
                            "plan": plan.model_dump(mode="json"),
                            "transport_cost": plan_transport_cost(plan),
                        })
                if node == "search_reply":
                    # 现查现答的地点图：前端挂在回答气泡下，纯展示
                    photos = out.get("poi_photos") or []
                    if photos:
                        yield _sse("photos", {"items": photos})
                # 节点附带的 AI 文本（追问 / 修改确认 / 报错）→ delta
                for msg in out.get("messages", []):
                    if getattr(msg, "content", None):
                        yield _sse("delta", {"text": msg.content})
                # 降级信息 → warn（降级是核心特性，必须让前端看见）
                for err in out.get("errors", []):
                    yield _sse("warn", {"message": err})

        if latest is not None:
            # 把跑完的状态落回会话，供下一轮 / GET /api/trip 使用
            session.messages = list(latest.get("messages", []))
            session.brief = latest["brief"]
            session.plan = latest.get("plan")
            session.candidates = latest.get("candidates", [])
            session.gather_meta = latest.get("gather_meta", {})
            session.asked_extras = list(latest.get("asked_extras") or [])
            session.sources = latest.get("sources", [])
            session.stage = latest.get("stage", "done")
            GLOBAL_POIS.update({p.poi_id: p for p in session.candidates})

        yield _sse("done", {})

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",   # 少了它浏览器 EventSource 不认
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",    # nginx 类代理不缓冲
        },
    )
