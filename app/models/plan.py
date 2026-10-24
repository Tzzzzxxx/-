# 产出层：行程物件
# 最重要的铁律（设计文档 §2.3）：Block 里只有 poi_id，没有任何展示数值。
# 前端拿 plan 后用 poi_id 回查事实层渲染。存了 name/rating 的副本，
# 改一版行程就会出现同一景点两个评分——引用完整性靠"只存 id"保证。

import datetime as dt  # 用模块别名：字段名 date 与类型名 date 同名会互相遮蔽
from typing import Literal

from pydantic import BaseModel

from app.models.brief import PlanningBrief
from app.models.facts import SourceRef, Weather


class TravelLeg(BaseModel):
    mode: Literal["walk", "drive", "transit"]
    minutes: int | None = None     # None = 路径服务失败，前端显示"待核实"
    distance_m: int | None = None


class Block(BaseModel):
    start: dt.time
    end: dt.time
    poi_id: str                    # 只存 id！展示值一律回查事实层
    travel_from_prev: TravelLeg | None = None
    reason: str = ""               # ≤30 字，含一个具体依据（compose 节点填写）


class AlternateItem(BaseModel):
    """落选项：硬过滤掉的高分 POI，附可归因原因——'落选解释'的数据来源。"""
    poi_id: str
    reason: str


class DayPlan(BaseModel):
    date: dt.date | None = None
    weather: Weather | None = None
    blocks: list[Block]
    warnings: list[str] = []


class TripPlan(BaseModel):
    version: int = 1
    brief_snapshot: PlanningBrief  # 生成时的约束快照，用于增量修改时 diff
    days: list[DayPlan]
    alternates: list[AlternateItem] = []
    sources: list[SourceRef] = []
    estimated_cost: float | None = None
