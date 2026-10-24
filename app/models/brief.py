# 约束层：用户明说的需求，增量合并
# 合并规则（设计文档 §2.2）：新抽的字段只覆盖非 None 的项，不是 dict.update

from datetime import date
from typing import Literal

from pydantic import BaseModel


class Party(BaseModel):
    adults: int = 1
    children: int = 0
    child_ages: list[int] = []


class PlanningBrief(BaseModel):
    city: str | None = None
    city_adcode: str | None = None
    date_start: date | None = None
    days: int | None = None
    party: Party = Party()
    budget: float | None = None          # 总预算（元）
    pace: Literal["relaxed", "normal", "packed"] | None = None
    interests: list[str] = []            # 自由标签：亲子/摄影/历史/美食/夜景/自然
    transport: Literal["walk", "transit", "drive"] | None = None
    must_go: list[str] = []
    avoid: list[str] = []

    def merge(self, other: "PlanningBrief") -> None:
        """把新抽取的 brief 合并进当前 brief（就地修改）。

        规则：other 里'未提及'的字段不动当前值。
        - None → 未提及，跳过
        - 空列表 → 未提及，跳过（extractor 对没说的字段会填 []，
          如果让空列表盖掉已有的 interests，第二句对话会丢掉第一句的约束）
        - Party 整体替换仅当 other 说出了人数信息（adults>1 或 children>0）
        """
        for name in type(self).model_fields:
            new_val = getattr(other, name)
            if new_val is None:
                continue
            if isinstance(new_val, list) and len(new_val) == 0:
                continue
            if isinstance(new_val, Party):
                if not (new_val.adults > 1 or new_val.children > 0):
                    continue
            setattr(self, name, new_val)

    def missing_critical(self) -> list[str]:
        """按优先级返回缺失的必填项，每次只取第一个（ask_missing 一次只问一个问题）。
        优先级：city > days > date_start（date 用于查天气和避闭馆日）。"""
        if not self.city:
            return ["city"]
        if self.days is None:
            return ["days"]
        if self.date_start is None:
            return ["date_start"]
        return []
