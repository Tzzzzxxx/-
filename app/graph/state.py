# 图状态（设计文档 §3.1）：显式 state 承载约束，而不是对话历史
# 这是"能中断、回滚、版本化"的结构前提

from __future__ import annotations

from typing import Annotated, Any, Literal

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages
from typing_extensions import TypedDict

from app.models.brief import PlanningBrief
from app.models.facts import Poi
from app.models.plan import TripPlan


class AgentState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    brief: PlanningBrief
    candidates: list[Poi]          # gather_facts 的原始产出（事实层，只读）
    plan: TripPlan | None
    memory_hits: list[Any]         # M2 偏好记忆，M1 恒为 []
    stage: Literal["new", "clarify", "gather", "plan", "modify", "done"]
    errors: list[str]              # 降级记录，最终进 warnings
    asked_extras: list[str]        # 已**了结**的软性项 key：用户明确答了/说了"随便"，
                                   # 或重问次数用尽后放弃（问出但未答的不进这里）
    ask_attempts: dict[str, int]   # 每个槽位已经追问过几次（上限 MAX_ASK_ATTEMPTS）
    pending_asks: list[str]        # 上一句追问覆盖、还等用户回答的槽位
    replan: bool                   # patch_plan 检测到"重新规划"意图 → 条件边回 extract_brief
    explain: bool                  # patch_plan 检测到"讲解/介绍"类问题 → 条件边进 explain 节点
    patch_failed: bool             # 修改没执行（听不懂/目标找不到）→ 条件边直接收尾，
                                   # 不许再跑 compose，否则"改不了"会和"已更新至 vN"并排出现
    intent: str                    # classify_intent 产出：modify|ask|new_trip|chitchat
    resolved_question: str         # 指代消解后的问题（下游讲解/查询节点统一读它）
    resolved_reference: str | None # 消解出的先行词实体；非空说明这句是代词指代
    last_focus: str | None         # 最近一次增量修改动过的点（poi_id），指代消解优先用它
    pending_search: dict | None    # search_reply 追问城市时记下待查对象 {keywords, question}
    poi_photos: list[dict]         # 本轮查到的地点图（search_reply 产出），供前端给回答配图
    # ---- M1 对设计文档 state 的两处实用扩展（节点间传参用）----
    gather_meta: dict              # {adcode, center, weathers} 采集期中间产物
    sources: list                  # list[SourceRef] 数据来源脚注
