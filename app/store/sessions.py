# 会话存储（M3-1）：多轮对话的中间状态都挂在这里
#
# 内存版实现——单进程演示够用。已知限制（设计文档未要求持久化）：
# 重启即丢会话；多 worker 部署时各进程状态不共享，须换 Redis/SQLite。

import uuid
from dataclasses import dataclass, field
from datetime import datetime

from langchain_core.messages import AnyMessage

from app.models.brief import PlanningBrief
from app.models.facts import Poi
from app.models.plan import TripPlan


@dataclass
class Session:
    """一个用户的完整对话状态：消息历史 + brief + 当前 plan + 事实层缓存。"""
    session_id: str
    created_at: datetime = field(default_factory=datetime.now)
    messages: list[AnyMessage] = field(default_factory=list)
    brief: PlanningBrief = field(default_factory=PlanningBrief)
    plan: TripPlan | None = None
    candidates: list[Poi] = field(default_factory=list)   # gather 的事实层（只读）
    gather_meta: dict = field(default_factory=dict)       # adcode/center/weathers
    sources: list = field(default_factory=list)
    stage: str = "new"                                    # new|clarify|done|modify
    asked_extras: list = field(default_factory=list)      # 已了结的软性项 key（答了/放弃/重问用尽）
    ask_attempts: dict = field(default_factory=dict)     # 每个槽位已追问次数
    pending_asks: list = field(default_factory=list)     # 上一句追问覆盖、还等回答的槽位
    last_focus: str | None = None                        # 最近一次增量修改动过的点（poi_id）
    pending_search: dict | None = None                   # search_reply 追问城市时的待查对象 {keywords, question}


_STORE: dict[str, Session] = {}

# 全局 POI 索引：GET /api/poi/{poi_id} 没有 session 上下文，从这查
# （gather 每次跑完把候选并进来；键为高德 poi_id，天然去重）
GLOBAL_POIS: dict[str, Poi] = {}


def create_session() -> Session:
    session = Session(session_id=uuid.uuid4().hex)
    _STORE[session.session_id] = session
    return session


def get_session(session_id: str) -> Session:
    """不存在抛 KeyError——API 层转成 404，本模块不依赖 FastAPI。"""
    return _STORE[session_id]
