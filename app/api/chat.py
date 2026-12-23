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


_PACE_LABELS = {"relaxed": "节奏轻松", "packed": "行程紧凑"}


def _memory_detail(out: dict) -> str:
    """memory_hits（形如 'interest:亲子'）渲染成可读标签。
    只用于 stage 事件（前端思考链），不进对话正文。"""
    hits = out.get("memory_hits") or []
    if not hits:
        return "回忆历史偏好"
    labels = []
    for hit in hits:
        val = hit.split(":", 1)[1] if ":" in hit else hit
        labels.append(_PACE_LABELS.get(val, val))
    return f"已用历史偏好：{'、'.join(labels)}"


# 节点名 → SSE stage 事件。映射表显式列出，新节点接入时漏映射会立刻可见。
def _cost_line(plan) -> str:
    """一句话说清这笔钱：几个人、含哪些、不含什么、超没超预算。

    只报一个总数会让用户以为住宿也算进去了。excluded 是数据缺口清单
    （没排到酒店 / 某类目无价格），必须写进句子里，不能只藏在数据结构里。
    """
    c = getattr(plan, "cost", None)
    if c is None or c.total is None:
        return "费用待核实（部分地点无价格）"
    line = f"预计 ¥{c.total:.0f}"
    detail = [f"{c.party_size} 人合计", "门票+餐饮"]
    if c.lodging:
        detail.append("住宿")
    if c.intercity:
        detail.append("大交通")
    line += f"（{'、'.join(detail)}）"
    # 市内交通是估算值，但预算口径不能当它不存在，否则"预算余"会虚高
    t_est = plan_transport_cost(plan) or 0.0
    spent = (c.total or 0) + t_est
    over = (round(spent - c.budget, 2)
            if c.budget and spent > c.budget else c.over)
    if over:
        line += f"，超预算约 ¥{over:.0f}"
    elif c.budget:
        line += f"，预算余 ¥{c.budget - spent:.0f}"
    if c.lodging_cap:
        # 房价拿不到，但"还剩多少钱住店"是能算的——给这个数，不给假房价
        line += f"；住宿每间夜预算约 ¥{c.lodging_cap:.0f}（房价需自行核实）"
    if c.excluded:
        line += "；未含" + "、".join(c.excluded)
    return line


_STAGE_EVENTS = {
    "classify_intent": None,  # 分类是路由内部动作，对用户静默
    "chitchat_reply": None,   # 寒暄回复走 messages → delta
    "clarify_reply": None,    # 无上下文指代的澄清回复走 messages → delta
    "extract_brief": lambda out: ("stage", {"stage": "extract", "detail": "理解需求中"}),
    "recall_memory": lambda out: ("stage", {"stage": "memory", "detail": _memory_detail(out)}),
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
    没有 plan（首轮或追问中）→ 继续新生成流程（brief 在 session 里累积）。

    2026-11-16 修：上一轮停在追问（stage=clarify）时必须原样带进去。
    这行以前恒返回 new/modify，route_entry 里 `stage == "clarify"` 那条
    bypass 在 API 链路成了死代码——因为 route_entry 的第二道判断是
    "缺项且没问过"，问过之后就放行了，可用户其实还没答。于是
    "到了打车" 这种短回答被送进意图分类器，判成寒暄，slot filling 断了。
    """
    if session.plan is None and session.stage == "clarify":
        return "clarify"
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
            "ask_attempts": session.ask_attempts,
            "pending_asks": session.pending_asks,
            "last_focus": session.last_focus,
            "pending_search": session.pending_search,
            "sources": session.sources,
        }
        graph = build_graph()
        latest: dict | None = None
        # 增量修改的那一轮，patch_plan 已经回过"已修改，现在是 vN"，
        # compose 再补一句"行程已生成/更新至 vN"就是重复播报（真机上两句
        # 黏在同一个气泡里）。这里只压正文，plan 事件照发——行情必须刷新。
        patched = False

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
                if node == "patch_plan" and out.get("plan") is not None:
                    patched = True
                if node == "compose":
                    plan = out.get("plan")
                    if plan is not None:
                        # 聊天流只发一行情报（天数/安排数/花费），逐块理由在
                        # 行程卡里——之前把每个 block 的 reason 全量倒进对话，
                        # 14 条"4.6分，就近解决用餐"刷屏且毫无信息量
                        if not patched:
                            n_blocks = sum(len(d.blocks) for d in plan.days)
                            yield _sse("delta", {"text":
                                f"行程已生成/更新至 v{plan.version}：{len(plan.days)} 天 · "
                                f"{n_blocks} 个安排 · {_cost_line(plan)}。"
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
            session.ask_attempts = dict(latest.get("ask_attempts") or {})
            session.pending_asks = list(latest.get("pending_asks") or [])
            session.last_focus = latest.get("last_focus")
            session.pending_search = latest.get("pending_search")
            session.sources = latest.get("sources", [])
            session.stage = latest.get("stage", "done")
            GLOBAL_POIS.update({p.poi_id: p for p in session.candidates})
            # 酒店不在 candidates（不参与排序排程），但前端要能点开它的详情，
            # 所以同样进"见过的 POI"索引——否则 /api/poi/{id} 会 404
            GLOBAL_POIS.update(session.gather_meta.get("lodgings") or {})

        yield _sse("done", {})

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",   # 少了它浏览器 EventSource 不认
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",    # nginx 类代理不缓冲
        },
    )
