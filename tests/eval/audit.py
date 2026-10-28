# 事实一致性审计器（设计文档 §11 口径）——M1-6 的 _audit_plan 提为共享模块
#
# 独立性纪律：本模块不 import app.graph / app.services 的任何生成侧代码，
# 只依赖模型定义。审计和被审计用同一份代码等于没审计。
#
# 口径：TripPlan 里出现的每个数字，必须能追溯到工具原值。
# 因为 Block 只存 poi_id，展示值天然回查事实层——所以审计点是 reason 文案
# 和 alternates：reason 里出现的数字 ⊆ 该 POI 的 {rating, price_avg} ∪ 当天天气温度。

import re

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def audit_plan(plan, facts: dict) -> list[str]:
    """返回违规清单；空 = 该 plan 事实一致率 100%。"""
    problems: list[str] = []

    for day in plan.days:
        allowed_day: set[float] = set()
        if day.weather is not None:
            allowed_day.add(float(day.weather.day_temp))
            allowed_day.add(float(day.weather.night_temp))
        for b in day.blocks:
            if b.poi_id not in facts:
                problems.append(f"block 引用了未知 poi_id={b.poi_id}")
                continue
            poi = facts[b.poi_id]
            allowed = set(allowed_day)
            if poi.rating is not None:
                allowed.add(round(float(poi.rating), 1))
            if poi.price_avg is not None:
                allowed.add(round(float(poi.price_avg), 1))
            for tok in _NUM_RE.findall(b.reason):
                if float(tok) not in allowed:
                    problems.append(
                        f"「{poi.name}」reason 数字 {tok} 不在事实集 {sorted(allowed)}: {b.reason}")
            if len(b.reason) > 30:
                problems.append(f"「{poi.name}」reason 超过 30 字")

    for alt in plan.alternates:
        if not alt.reason:
            problems.append(f"落选项 {alt.poi_id} 没有可归因原因")
        if alt.poi_id not in facts:
            problems.append(f"alternates 引用了未知 poi_id={alt.poi_id}")

    if plan.version != 1:
        problems.append(f"首版 version 应为 1，实际 {plan.version}")
    return problems
