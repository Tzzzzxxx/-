# 卡片状态标签（设计文档 §前端"卡片字段：名称/状态标签（需预约·雨天备选·夜间）"）
#
# 定位：纯派生显示状态——从 事实层(Poi) + 天气(Weather) + 时间轴 现算，绝不入库。
# Block 只存 poi_id 的铁律不被破坏：标签是 API/前端渲染时用 poi 回查事实层后算出来的。
#
# 规则口径（设计文档只给了三个标签名没给判定规则，以下为保守解释，已向用户报备）：
#   需预约  = 类目是博物馆/寺庙（此类目通常需提前购票预约——是类目规则，不是事实数字）
#   雨天备选 = 当天有雨 且 该点 indoor=True（雨天的可靠选择；outdoor 的已在排程时被降权）
#   夜间    = 开始 ≥17:30 或 结束 >18:30（占用了晚间时段的安排）

from __future__ import annotations

import datetime as dt

from app.models.facts import Poi, Weather

_RESERVATION_CATEGORIES = {"museum", "temple"}
_NIGHT_START = 17 * 60 + 30
_NIGHT_END = 18 * 60 + 30


def block_labels(poi: Poi, weather: Weather | None, start: dt.time,
                 end: dt.time) -> list[str]:
    """给单个 block 算状态标签。顺序固定：需预约 → 雨天备选 → 夜间。"""
    labels: list[str] = []
    if poi.category in _RESERVATION_CATEGORIES:
        labels.append("需预约")
    if weather is not None and weather.is_rainy and poi.indoor is True:
        labels.append("雨天备选")
    if _tmin(start) >= _NIGHT_START or _tmin(end) > _NIGHT_END:
        labels.append("夜间")
    return labels


def plan_labels(plan, facts: dict[str, Poi]) -> dict[str, list[str]]:
    """整份 plan 的标签映射 {poi_id: labels}（同点多天合并去重，保持稳定顺序）。"""
    out: dict[str, list[str]] = {}
    order = ["需预约", "雨天备选", "夜间"]
    for day in plan.days:
        for b in day.blocks:
            poi = facts.get(b.poi_id)
            if poi is None:
                continue
            for lb in block_labels(poi, day.weather, b.start, b.end):
                got = out.setdefault(b.poi_id, [])
                if lb not in got:
                    got.append(lb)
    # 统一输出顺序，保证同一地点每次渲染一致
    for k in out:
        out[k].sort(key=order.index)
    return out


def _tmin(t: dt.time) -> int:
    return t.hour * 60 + t.minute
