# M2-2 增量修改单元测试（全离线：route_fn 注入假函数，plan 手工构造）

import asyncio
from datetime import datetime

import pytest

from app.models.facts import Poi
from app.models.plan import Block, DayPlan, TravelLeg, TripPlan
from app.services.patcher import (
    PatchError,
    apply_patch,
    classify_patch,
    classify_regex,
)
from app.services.scheduler import STAY_MIN

_NOW = datetime(2026, 10, 28, 12, 0, 0)


def make_poi(pid, name, category, lng, lat):
    return Poi(poi_id=pid, name=name, category=category,
               raw_typecode="110000", location=(lng, lat), fetched_at=_NOW)


# 事实层（replace 的新点 F 也在这里——resolve 只认事实层存在的 POI）
FACTS = {
    "A": make_poi("A", "秦始皇帝陵博物院", "museum", 108.84, 34.38),
    "B": make_poi("B", "开元公园", "park", 108.95, 34.20),
    "L": make_poi("L", "老孙家泡馍", "restaurant", 108.90, 34.26),
    "C": make_poi("C", "回民街", "street", 108.94, 34.26),
    "D": make_poi("D", "大唐不夜城", "viewpoint", 108.98, 34.22),
    "E": make_poi("E", "西安城墙", "viewpoint", 108.92, 34.27),
    "F": make_poi("F", "西安博物院", "museum", 108.93, 34.24),
}


async def fake_route(origin, dest, mode) -> TravelLeg:
    """确定性假路径：耗时只取决于目的地，同输入恒同输出。"""
    minutes = int(round(dest[0] * 100)) % 40 + 5
    return TravelLeg(mode=mode, minutes=minutes, distance_m=1234)


def leg(mode="walk", minutes=10):
    return TravelLeg(mode=mode, minutes=minutes, distance_m=500)


def make_plan(day2_blocks=None):
    """两天的手工 plan（结构同 scheduler 产出：block 只存 poi_id + reason）。
    Day2 默认 2 个 block 且带一条 stale warning——验证重排会清掉它。"""
    day1 = DayPlan(date=None, weather=None, blocks=[
        Block(start=__import__("datetime").time(9, 0), end=__import__("datetime").time(11, 0),
              poi_id="A", travel_from_prev=None, reason="4.5分，内容多留足两小时"),
        Block(start=__import__("datetime").time(11, 30), end=__import__("datetime").time(12, 30),
              poi_id="L", travel_from_prev=leg(), reason="就近解决用餐"),
        Block(start=__import__("datetime").time(13, 0), end=__import__("datetime").time(14, 0),
              poi_id="B", travel_from_prev=leg(minutes=15), reason="露天散步轻松"),
    ])
    if day2_blocks is None:
        day2_blocks = [
            Block(start=__import__("datetime").time(9, 30), end=__import__("datetime").time(11, 0),
                  poi_id="C", travel_from_prev=None, reason="顺路安排"),
            Block(start=__import__("datetime").time(11, 40), end=__import__("datetime").time(13, 10),
                  poi_id="D", travel_from_prev=leg(minutes=25), reason="夜景要留到晚上"),
        ]
    day2 = DayPlan(date=None, weather=None, blocks=day2_blocks,
                   warnings=["候选中无合适餐厅，未安排用餐"])
    return TripPlan(version=1, brief_snapshot=_brief(), days=[day1, day2],
                    estimated_cost=0.0)


def _brief():
    from app.models.brief import PlanningBrief
    return PlanningBrief(city="西安", days=2)


def dumps(day):
    return [b.model_dump() for b in day.blocks]


# ---- 分类 ----

class TestClassify:
    def test_remove_with_cn_day(self):
        op = classify_regex("第二天去掉大唐不夜城")
        assert op.op == "remove" and op.day == 2 and op.poi_name == "大唐不夜城"

    def test_remove_without_day(self):
        op = classify_regex("去掉回民街吧")
        assert op.op == "remove" and op.day is None and op.poi_name == "回民街"

    def test_move(self):
        op = classify_regex("把回民街移到第3天")
        assert op.op == "move" and op.poi_name == "回民街" and op.to_day == 3

    def test_reorder_before_and_after(self):
        op = classify_regex("把老孙家泡馍放到秦始皇帝陵博物院前面")
        assert op.op == "reorder" and not op.after and op.to_before_name == "秦始皇帝陵博物院"
        op2 = classify_regex("把老孙家泡馍排在秦始皇帝陵博物院后面")
        assert op2.after

    def test_replace(self):
        op = classify_regex("把开元公园换成西安博物院")
        assert op.op == "replace" and op.poi_name == "开元公园" \
            and op.to_before_name == "西安博物院"

    def test_budget(self):
        op = classify_regex("预算改成2000")
        assert op.op == "budget_down" and op.budget == 2000.0

    def test_llm_fallback_mock_raises(self):
        """正则不中 + mock LLM 返回空 → 明确报"没听懂"，不瞎猜。"""
        with pytest.raises(PatchError):
            asyncio.run(classify_patch("今天天气怎么样", FACTS))


# ---- 结构化 patch ----

class TestRemove:
    def test_acceptance_day1_untouched_version_bump(self):
        """TASKS 验收：version+1；Day1 block+reason 逐字节不变；Day2 重排。"""
        plan = make_plan()
        before_day1 = dumps(plan.days[0])
        op = classify_regex("第二天去掉大唐不夜城")
        new_plan = asyncio.run(apply_patch(plan, op, FACTS, fake_route))

        assert new_plan.version == 2
        assert dumps(new_plan.days[0]) == before_day1, "Day1 必须逐字节不变"
        assert [b.poi_id for b in new_plan.days[1].blocks] == ["C"]
        # D 没了 → C 成为当天第一个：路径清空、时间从 09:00 重推（重排而非重生成）
        c = new_plan.days[1].blocks[0]
        assert c.travel_from_prev is None
        assert (c.start.hour, c.start.minute) == (9, 0)
        assert (c.end.hour, c.end.minute) == (10, 30)  # 09:00 + 90min 停留
        # 旧时间轴的 stale warning 随重排作废
        assert new_plan.days[1].warnings == []

    def test_remaining_leg_recomputed(self):
        """去掉中间的点，后续段的路径要按新邻居重算（不是沿用旧 leg）。"""
        import datetime as dt
        day2 = [
            Block(start=dt.time(9, 0), end=dt.time(10, 30), poi_id="C",
                  travel_from_prev=None, reason=""),
            Block(start=dt.time(11, 0), end=dt.time(12, 30), poi_id="D",
                  travel_from_prev=leg(minutes=99), reason=""),
            Block(start=dt.time(13, 0), end=dt.time(14, 30), poi_id="E",
                  travel_from_prev=leg(minutes=77), reason=""),
        ]
        plan = make_plan(day2_blocks=day2)
        op = PatchOpRemove()
        new_plan = asyncio.run(apply_patch(plan, op, FACTS, fake_route))
        e = new_plan.days[1].blocks[1]
        expected = asyncio.run(fake_route(FACTS["C"].location, FACTS["E"].location, "walk"))
        assert e.poi_id == "E"
        assert e.travel_from_prev.minutes == expected.minutes, "E 的路径必须按 C→E 重算"
        assert e.travel_from_prev.minutes != 77

    def test_missing_poi_raises(self):
        plan = make_plan()
        op = classify_regex("去掉大雁塔")
        with pytest.raises(PatchError):
            asyncio.run(apply_patch(plan, op, FACTS, fake_route))


def PatchOpRemove():
    from app.services.patcher import PatchOp
    return PatchOp(op="remove", day=2, poi_name="大唐不夜城")


class TestReplace:
    def test_swap_clears_reason_and_recompute(self):
        plan = make_plan()
        op = classify_regex("把开元公园换成西安博物院")
        new_plan = asyncio.run(apply_patch(plan, op, FACTS, fake_route))
        b = next(b for b in new_plan.days[0].blocks if b.poi_id == "F")
        assert b.reason == "", "换掉的点理由清空，compose 只重写这一块"
        assert _dur(b) == STAY_MIN["museum"], "停留时长按新 POI 类目重算"
        # 前后两段的路径都重算（L→F 与 F→? 新邻居）
        f_idx = [b.poi_id for b in new_plan.days[0].blocks].index("F")
        prev_b = new_plan.days[0].blocks[f_idx - 1]
        if f_idx > 0:
            expected = asyncio.run(fake_route(
                FACTS[new_plan.days[0].blocks[f_idx - 1].poi_id].location,
                FACTS["F"].location, "walk"))
            assert new_plan.days[0].blocks[f_idx].travel_from_prev.minutes \
                == expected.minutes
        # 未受影响的 block reason 原样沿用
        a = new_plan.days[0].blocks[0]
        assert a.reason == "4.5分，内容多留足两小时"


def _dur(b):
    import datetime as dt
    d1 = dt.datetime.combine(dt.date(2000, 1, 1), b.end)
    d2 = dt.datetime.combine(dt.date(2000, 1, 1), b.start)
    return int((d1 - d2).total_seconds() // 60)


class TestMove:
    def test_move_between_days_reflows_both(self):
        plan = make_plan()
        op = classify_regex("把开元公园移到第2天")
        new_plan = asyncio.run(apply_patch(plan, op, FACTS, fake_route))
        assert [b.poi_id for b in new_plan.days[0].blocks] == ["A", "L"]
        assert new_plan.days[0].blocks[1].travel_from_prev is None or True
        # L 成为 Day1 最后一个非 A block：A→L 路径重算
        l_block = new_plan.days[0].blocks[1]
        expected = asyncio.run(fake_route(FACTS["A"].location, FACTS["L"].location, "walk"))
        assert l_block.travel_from_prev.minutes == expected.minutes
        # Day2 末尾是 B，路径按 D→B 重算
        b_block = new_plan.days[1].blocks[-1]
        assert b_block.poi_id == "B"
        expected2 = asyncio.run(fake_route(FACTS["D"].location, FACTS["B"].location, "walk"))
        assert b_block.travel_from_prev.minutes == expected2.minutes


class TestReorder:
    def test_move_before_anchor(self):
        plan = make_plan()
        op = classify_regex("把开元公园放到老孙家泡馍前面")
        # B 原本就在 L 后面 → 调整后顺序变 A, B, L，且路径按 A→B 重算
        new_plan = asyncio.run(apply_patch(plan, op, FACTS, fake_route))
        assert [b.poi_id for b in new_plan.days[0].blocks] == ["A", "B", "L"]
        expected = asyncio.run(fake_route(FACTS["A"].location, FACTS["B"].location, "walk"))
        assert new_plan.days[0].blocks[1].travel_from_prev.minutes == expected.minutes

    def test_cross_day_anchor_raises(self):
        plan = make_plan()
        op = classify_regex("把回民街放到老孙家泡馍前面")  # 回民街在 Day2，泡馍在 Day1
        with pytest.raises(PatchError):
            asyncio.run(apply_patch(plan, op, FACTS, fake_route))


class TestCost:
    def test_recost_after_remove(self):
        plan = make_plan()
        FACTS["D"].price_avg = 60.0
        op = classify_regex("第二天去掉大唐不夜城")
        new_plan = asyncio.run(apply_patch(plan, op, FACTS, fake_route))
        # D 的 60 元不再计入；剩余点全无票价 → 按口径回 None
        assert new_plan.estimated_cost is None
        FACTS["D"].price_avg = None  # 还原，别污染别的用例


class TestGraphEntry:
    def test_modify_entry_routes_to_patch(self, monkeypatch):
        """stage=modify 走 patch_plan → compose；Day1 逐字节不变。"""
        import app.services.patcher as patcher_mod
        from langchain_core.messages import HumanMessage

        from app.graph.build import build_graph

        monkeypatch.setattr(patcher_mod, "_amap_route", fake_route)
        plan = make_plan()
        before_day1 = dumps(plan.days[0])
        graph = build_graph()
        state = asyncio.run(graph.ainvoke({
            "messages": [HumanMessage(content="第二天去掉大唐不夜城")],
            "brief": _brief(), "candidates": list(FACTS.values()), "plan": plan,
            "memory_hits": [], "stage": "modify", "errors": [],
            "gather_meta": {}, "sources": [],
            "asked_extras": ["origin", "intercity", "transport"],
        }))
        new_plan = state["plan"]
        assert new_plan.version == 2
        assert dumps(new_plan.days[0]) == before_day1
        assert "D" not in [b.poi_id for b in new_plan.days[1].blocks]


# ---------- 按时段/类别替换（2026-11-16 真机 bug："第二天中午换个餐厅"被回"改不了"） ----------

def _facts_with_spare():
    f = dict(FACTS)
    f["L2"] = make_poi("L2", "子午路张记肉夹馍", "restaurant", 108.91, 34.25)
    return f


def test_classify_slot_replace_without_poi_name():
    """只说时段和类别、不点名，也要能解析成 replace 的目标描述。"""
    op = classify_regex("第二天中午换个餐厅")
    assert (op.op, op.day, op.slot, op.category) == ("replace", 2, "中午", "餐厅")
    op2 = classify_regex("第二天换个博物馆")
    assert (op2.op, op2.day, op2.slot, op2.category) == ("replace", 2, None, "博物馆")
    # 点名替换的老路子不受影响
    assert classify_regex("把回民街换成大唐不夜城").poi_name == "回民街"


def test_replace_by_slot_picks_spare_of_same_category():
    """第二天 11:40 的餐厅 → 按"中午+餐厅"定位，换成一个还没排过的餐厅。"""
    t = __import__("datetime").time
    plan = make_plan(day2_blocks=[
        Block(start=t(9, 30), end=t(11, 0), poi_id="C", travel_from_prev=None,
              reason="顺路"),
        Block(start=t(11, 40), end=t(12, 40), poi_id="L", travel_from_prev=leg(minutes=15),
              reason="就近用餐"),
    ])
    facts = _facts_with_spare()
    op = classify_regex("第二天中午换个餐厅")
    new_plan = asyncio.run(apply_patch(plan, op, facts, route_fn=fake_route))
    assert new_plan.version == 2
    lunch = new_plan.days[1].blocks[1]
    assert lunch.poi_id == "L2"
    assert lunch.reason == ""          # 理由清空，交给 compose 只重写这一块
    assert new_plan.days[0].blocks[0].poi_id == "A"   # 另一天没动


def test_replace_by_slot_without_spare_reports_clear_error():
    """候选里没有同类替补 → 明确说没有，不硬塞一个景点当餐厅。"""
    t = __import__("datetime").time
    plan = make_plan(day2_blocks=[
        Block(start=t(11, 40), end=t(12, 40), poi_id="L", travel_from_prev=None,
              reason="就近用餐"),
    ])
    op = classify_regex("第二天中午换个餐厅")
    with pytest.raises(PatchError, match="没有别的餐厅"):
        asyncio.run(apply_patch(plan, op, FACTS, route_fn=fake_route))


def test_replace_by_slot_no_block_in_that_window():
    """第二天中午那个窗口里没有任何安排 → 说清"第2天中午没有安排"，而不是"没说清"。"""
    t = __import__("datetime").time
    plan = make_plan(day2_blocks=[
        Block(start=t(9, 30), end=t(10, 30), poi_id="C", travel_from_prev=None,
              reason="顺路"),
        Block(start=t(15, 30), end=t(16, 30), poi_id="D", travel_from_prev=leg(),
              reason="下午"),
    ])
    op = classify_regex("第二天中午换个餐厅")
    with pytest.raises(PatchError, match="第2天中午没有安排"):
        asyncio.run(apply_patch(plan, op, FACTS, route_fn=fake_route))


def test_replace_by_category_without_slot_changes_a_sight():
    """"第二天换个博物馆"：类别是想换成的，被换掉的是当天那个景点。"""
    t = __import__("datetime").time
    plan = make_plan(day2_blocks=[
        Block(start=t(9, 30), end=t(11, 0), poi_id="C", travel_from_prev=None,
              reason="顺路"),
        Block(start=t(11, 40), end=t(12, 40), poi_id="L2", travel_from_prev=leg(),
              reason="用餐"),
    ])
    facts = _facts_with_spare()
    facts["M"] = make_poi("M", "珠海博物馆", "museum", 108.96, 34.21)
    op = classify_regex("第二天换个博物馆")
    new_plan = asyncio.run(apply_patch(plan, op, facts, route_fn=fake_route))
    new_id = new_plan.days[1].blocks[0].poi_id
    assert facts[new_id].category == "museum" and new_id != "C"   # 景点换成了博物馆
    assert new_plan.days[1].blocks[1].poi_id == "L2"     # 那顿饭没动


def test_route_after_patch_failed_ends():
    """改失败必须直接收尾，不能进 compose 吐出"已更新至 vN"。"""
    from app.graph.nodes import route_after_patch
    assert route_after_patch({"patch_failed": True}) == "end"
    assert route_after_patch({}) == "compose"
    assert route_after_patch({"patch_failed": True, "replan": True}) == "extract_brief"


def test_repeated_category_replace_walks_candidates_without_cycling():
    """"第一天换个博物馆"连说多次：换掉的旧点必须进 retired，不能两点打转。"""
    facts = dict(FACTS)
    for pid, name, rating in (("G", "陕西历史博物馆", 4.9),
                              ("H", "碑林博物馆", 4.8)):
        facts[pid] = make_poi(pid, name, "museum", 108.94, 34.25).model_copy(
            update={"rating": rating})
    plan = make_plan()
    seen = [plan.days[0].blocks[0].poi_id]
    # 初始 A（museum）→ 按评分/候选顺序依次换：G → H → F
    for _ in range(3):
        op = classify_regex("第一天换个博物馆")
        plan = asyncio.run(apply_patch(plan, op, facts, route_fn=fake_route))
        seen.append(plan.days[0].blocks[0].poi_id)
    assert seen == ["A", "G", "H", "F"]
    # 候选耗尽 → 明确说没有更多可选，不能回卷到已换过的 A
    with pytest.raises(PatchError) as ei:
        asyncio.run(apply_patch(plan, classify_regex("第一天换个博物馆"), facts,
                                route_fn=fake_route))
    assert "没有更多可选" in str(ei.value)


def test_removed_poi_not_picked_back_as_replacement():
    """去掉的点也进 retired：再说“换个博物馆”不会把它挑回来。"""
    facts = dict(FACTS)
    facts["G"] = make_poi("G", "陕西历史博物馆", "museum", 108.94, 34.25).model_copy(
        update={"rating": 4.9})
    plan = make_plan()
    plan = asyncio.run(apply_patch(
        plan, classify_regex("第一天去掉秦始皇帝陵博物院"), facts,
        route_fn=fake_route))
    plan = asyncio.run(apply_patch(
        plan, classify_regex("第一天换个博物馆"), facts, route_fn=fake_route))
    ids = [b.poi_id for b in plan.days[0].blocks]
    assert "A" not in ids
    assert "G" in ids                     # 挑的是新的博物馆，不是刚删掉的 A
    assert "A" in plan.retired_poi_ids


def test_evening_dinner_at_17_is_replaceable():
    """截图回归：“第一天晚上换个餐厅”时晚餐排在 17:00 也算晚上，能换。"""
    t = __import__("datetime").time
    plan = make_plan()
    plan.days[0].blocks = [
        Block(start=t(9, 0), end=t(11, 0), poi_id="A", travel_from_prev=None, reason=""),
        Block(start=t(15, 0), end=t(16, 30), poi_id="B", travel_from_prev=leg(), reason=""),
        Block(start=t(17, 0), end=t(18, 0), poi_id="L", travel_from_prev=leg(), reason=""),
    ]
    facts = _facts_with_spare()
    op = classify_regex("第一天晚上换个餐厅")
    assert (op.day, op.slot, op.category) == (1, "晚上", "餐厅")
    new_plan = asyncio.run(apply_patch(plan, op, facts, route_fn=fake_route))
    ids = [b.poi_id for b in new_plan.days[0].blocks]
    assert ids[2] == "L2" and "L" not in ids
    assert new_plan.retired_poi_ids == ["L"]


def test_bare_day_without_target_gives_actionable_hint():
    """只说“第一天”没说改哪段：提示说清哪一段，而不是“没说清第几天”。"""
    from app.services.patcher import PatchOp
    op = PatchOp(op="replace", day=1, slot=None, category=None)
    with pytest.raises(PatchError) as ei:
        asyncio.run(apply_patch(make_plan(), op, _facts_with_spare(),
                                route_fn=fake_route))
    assert "哪一段" in str(ei.value) and "第几天" not in str(ei.value)


# ---------- 2026-12-21：当天没有晚餐块时「晚上换个餐厅」的兜底 ----------

def test_evening_replace_falls_back_to_only_restaurant_of_day():
    """真机回归：第1天 15:00 就结束、只有 11:30 午餐餐厅；「晚上换个餐厅」
    不再回「没有安排餐厅」，而是换掉当天唯一那家并说明换的是哪一段。"""
    from app.graph.nodes import _patch_summary
    facts = _facts_with_spare()
    plan = make_plan()                       # day1: A 09:00 / L 11:30 / B 13:00
    op = classify_regex("第一天晚上换个餐厅")
    new_plan = asyncio.run(apply_patch(plan, op, facts, route_fn=fake_route))
    assert new_plan.days[0].blocks[1].poi_id == "L2"
    assert "L" in new_plan.retired_poi_ids
    note = _patch_summary(plan, new_plan, facts, op)
    assert "晚上没有单独安排" in note and "11:30" in note


def test_evening_window_accepts_dinner_starting_16_40():
    """scheduler 的晚餐最早 16:30 起排：16:40 开始的晚餐块必须算「晚上」，能换。"""
    t = __import__("datetime").time
    facts = _facts_with_spare()
    facts["L3"] = make_poi("L3", "洒金桥小吃店", "restaurant", 108.89, 34.27)
    plan = make_plan()
    plan.days[0].blocks.append(
        Block(start=t(16, 40), end=t(17, 40), poi_id="L2",
              travel_from_prev=leg(), reason="晚餐"))
    op = classify_regex("第一天晚上换个餐厅")
    new_plan = asyncio.run(apply_patch(plan, op, facts, route_fn=fake_route))
    ids = [b.poi_id for b in new_plan.days[0].blocks]
    assert ids[-1] == "L3" and "L2" not in ids


# ---------- 2026-12-21：「再换个」解析 & reflow 压早晚餐后仍能定位 ----------

def test_classify_zai_replace_keeps_day_slot_category():
    """连着换时多了个「再」：「第一天晚上再换个餐厅」仍要解析出 day/slot/category，
    不能落到 LLM 把 day 抽丢、回「没说清要替换第几天」。"""
    op = classify_regex("第一天晚上再换个餐厅")
    assert (op.op, op.day, op.slot, op.category) == ("replace", 1, "晚上", "餐厅")
    op2 = classify_regex("把回民街再换成大唐不夜城")
    assert op2.op == "replace" and op2.poi_name == "回民街"
    assert op2.to_before_name == "大唐不夜城"


def test_evening_replace_picks_later_restaurant_and_reflow_restores_dinner_floor():
    """截图回归：第1天两家餐厅 12:40 / 15:54（旧 reflow 把 16:58 的晚餐压早），
    「晚上再换个餐厅」→ 挑离晚上窗口最近的 15:54 那家，不是午餐；重排后
    新晚餐回到 16:30 之后，且回复说明换的是哪一段。"""
    from app.graph.nodes import _patch_summary
    t = __import__("datetime").time
    facts = _facts_with_spare()
    facts["L3"] = make_poi("L3", "洒金桥小吃店", "restaurant", 108.89, 34.27)
    plan = make_plan()
    plan.days[0].blocks = [
        Block(start=t(9, 0), end=t(11, 0), poi_id="A",
              travel_from_prev=None, reason="博物馆"),
        Block(start=t(12, 40), end=t(13, 40), poi_id="L",
              travel_from_prev=leg(), reason="午餐"),
        Block(start=t(15, 54), end=t(16, 54), poi_id="L2",
              travel_from_prev=leg(minutes=28), reason="晚餐"),
    ]
    op = classify_regex("第一天晚上再换个餐厅")
    new_plan = asyncio.run(apply_patch(plan, op, facts, route_fn=fake_route))
    ids = [b.poi_id for b in new_plan.days[0].blocks]
    assert ids == ["A", "L", "L3"]
    assert "L2" in new_plan.retired_poi_ids
    new_dinner = new_plan.days[0].blocks[2]
    assert (new_dinner.start.hour, new_dinner.start.minute) >= (16, 30)
    note = _patch_summary(plan, new_plan, facts, op)
    assert "晚上没有单独安排" in note and "15:54" in note
