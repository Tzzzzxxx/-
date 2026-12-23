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
    # 当晚住哪。不进 Block：Block 占白天时间轴，酒店不占时间，
    # 混进去会被渲染成"19:00-20:00 的景点"并挤掉一个景点位。
    # 和 Block 同一条铁律：只存 id，展示值回查事实层。
    lodging_poi_id: str | None = None


class CostBreakdown(BaseModel):
    """费用明细。展示层直接用它，不要再自己乘人数。

    口径（2026-11-15 统一定义，之前 sum(price_avg) 按一人算，3 人出行严重低估）：
      tickets / meals 已经是**总价**（人均单价 × 人数），不是人均；
      intercity 是用户口述的大交通，不乘人数；
      excluded 列出没算进来的项——住宿恒在其中（没有可靠数据源，
              静默省略会让预算看起来比实际宽裕得多）。
    """
    party_size: int
    tickets: float | None = None     # 门票合计（已知价格的景点）
    meals: float | None = None       # 餐饮合计（午/晚餐人均 × 人数）
    lodging: float | None = None     # 住宿合计；高德不提供房价，当前恒为 None
    lodging_cap: float | None = None # 每间夜预算 = (预算 − 已知花费) ÷ 间夜数，纯计算值
    intercity: float | None = None   # 大交通（用户口述）
    total: float | None = None       # 以上已知项之和
    budget: float | None = None
    over: float | None = None        # 超出预算的金额；None = 没超或无法判断
    excluded: list[str] = []


class TripPlan(BaseModel):
    version: int = 1
    # 被替换/去掉过的点。候选池挑替补时要排除它们，否则旧点回流后靠评分
    # 再次胜出，会和新点来回切换（"换个博物馆"永远在两个馆之间打转）。
    retired_poi_ids: list[str] = []
    brief_snapshot: PlanningBrief  # 生成时的约束快照，用于增量修改时 diff
    days: list[DayPlan]
    alternates: list[AlternateItem] = []
    sources: list[SourceRef] = []
    estimated_cost: float | None = None   # 总价（门票+餐饮+大交通，已乘人数）
    cost: CostBreakdown | None = None     # 同一笔钱的分项与预算比对
