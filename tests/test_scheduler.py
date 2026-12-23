# M1-5 验收（TASKS.md）：12 候选 → Day1 3 个景点 block、时间不重叠、12:00 有午餐、
# 相邻段都有 travel_from_prev、超收工砍末尾换下一个。全离线：route_fn 注入假路径。

import asyncio
from datetime import datetime

from app.models.brief import PlanningBrief
from app.models.facts import Poi
from app.models.plan import TravelLeg
from app.services.scheduler import ScheduleResult, schedule_day


def make_poi(poi_id, name, category, rating=4.5, price_avg=None,
             location=(108.95, 34.27), open_hours=None) -> Poi:
    return Poi(
        poi_id=poi_id, name=name, category=category, raw_typecode="000000",
        location=location, rating=rating, price_avg=price_avg, address="",
        open_hours=open_hours, fetched_at=datetime(2026, 10, 28, 12, 0),
    )


def make_candidates() -> list[Poi]:
    """12 个候选：9 个景点（最高分是博物馆当锚点）+ 3 个餐厅。"""
    return [
        make_poi("M1", "陕西历史博物馆", "museum", rating=4.8),
        make_poi("M2", "碑林博物馆", "museum", rating=4.6),
        make_poi("M3", "自然博物馆", "museum", rating=4.5),
        make_poi("M4", "民俗博物馆", "museum", rating=4.4),
        make_poi("P1", "兴庆宫公园", "park", rating=4.4),
        make_poi("S1", "回民街", "street", rating=4.3),
        make_poi("T1", "大雁塔", "viewpoint", rating=4.6),
        make_poi("O1", "书院门", "other", rating=4.2),
        make_poi("O2", "永兴坊", "street", rating=4.1),
        make_poi("R1", "评分最高餐厅", "restaurant", rating=4.7, price_avg=80.0),
        make_poi("R2", "次优餐厅", "restaurant", rating=4.3, price_avg=60.0),
        make_poi("R3", "第三餐厅", "restaurant", rating=4.0, price_avg=50.0),
    ]


BRIEF = PlanningBrief(city="西安", days=1)

FAR = (109.9, 34.9)  # 距锚点远的位置，配合假 route 的 600 分钟模拟"放不下"


def fake_route_factory(far_minutes: int = 600, near_minutes: int = 20):
    """假 route_fn：目的地是 FAR 坐标返回超长耗时，其余返回固定分钟数。"""
    async def fake_route(origin, dest, mode):
        if dest == FAR:
            return TravelLeg(mode="drive", minutes=far_minutes, distance_m=90000)
        return TravelLeg(mode="drive", minutes=near_minutes, distance_m=8000)
    return fake_route


def run(candidates, brief, **kw) -> ScheduleResult:
    return asyncio.run(schedule_day(
        candidates, brief, route_fn=fake_route_factory(**kw.pop("route_kw", {})), **kw
    ))


def minute(block) -> tuple[int, int]:
    return block.start.hour * 60 + block.start.minute, block.end.hour * 60 + block.end.minute


class TestBasicDay:
    def test_three_sight_blocks_with_lunch(self):
        res = run(make_candidates(), BRIEF)
        sights = [b for b in res.day.blocks if b.poi_id.startswith("M") or
                  b.poi_id in ("P1", "S1", "T1", "O1", "O2")]
        meals = [b for b in res.day.blocks if b.poi_id.startswith("R")]
        assert len(sights) == 3, f"应有 3 个景点 block，实际 {len(sights)}"
        assert len(meals) >= 1, "应有午餐 block"

    def test_no_time_overlap(self):
        res = run(make_candidates(), BRIEF)
        blocks = sorted(res.day.blocks, key=lambda b: b.start)
        for prev_b, next_b in zip(blocks, blocks[1:]):
            assert minute(prev_b)[1] <= minute(next_b)[0], \
                f"{prev_b.poi_id}({minute(prev_b)}) 与 {next_b.poi_id} 重叠"

    def test_lunch_covers_noon(self):
        """12:00 应落在某个餐厅 block 内。"""
        res = run(make_candidates(), BRIEF)
        meals = [b for b in res.day.blocks if b.poi_id.startswith("R")]
        assert any(s <= 12 * 60 < e for s, e in map(minute, meals)), \
            "没有餐厅 block 覆盖 12:00"

    def test_travel_from_prev_present(self):
        """除第一个 block 外，相邻段都有 travel_from_prev。"""
        res = run(make_candidates(), BRIEF)
        blocks = sorted(res.day.blocks, key=lambda b: b.start)
        for b in blocks[1:]:
            assert b.travel_from_prev is not None, f"{b.poi_id} 缺 travel_from_prev"

    def test_estimated_cost_sums_prices(self):
        res = run(make_candidates(), BRIEF)
        used_ids = {b.poi_id for b in res.day.blocks}
        expected = sum(p.price_avg for p in make_candidates()
                       if p.poi_id in used_ids and p.price_avg is not None)
        assert res.estimated_cost == expected


class TestCutoff:
    def test_over_runway_dropped_and_next_swapped_in(self):
        """远景点（600min 路程）放不下被砍，后续近景点仍被排入——'换下一个'而非终止。"""
        candidates = make_candidates()
        # rating 4.75：排在锚点 M1(4.8) 之后、其余景点之前，保证它是"第二顺位"
        far = make_poi("FAR1", "远郊山庄", "viewpoint", rating=4.75, location=FAR)
        candidates.append(far)
        res = run(candidates, BRIEF)
        ids = [b.poi_id for b in res.day.blocks]
        assert "FAR1" not in ids, "远景点应被砍"
        assert len(ids) >= 3, "砍掉远景点后应继续排入后续近景点"

    def test_all_blocks_end_before_runway(self):
        res = run(make_candidates(), PlanningBrief(city="西安", days=1, pace="relaxed"))
        for b in res.day.blocks:
            assert minute(b)[1] <= 19 * 60 + 30, \
                f"{b.poi_id} 结束于 {b.end}，超过 relaxed 收工 19:30"

    def test_closing_hours_unfit_swapped_out(self):
        """确证营业时间放不下 → 换下一个候选（M3-3 评测抓出的缺陷，修复回归）。
        窗口只有 90 分钟，博物馆默认停留 120 分钟 → 永远放不下。"""
        candidates = make_candidates()
        narrow = make_poi("NAR1", "窄窗口馆", "museum", rating=4.85,
                          open_hours="14:00-15:30")
        candidates.insert(1, narrow)  # 分数第二，紧随锚点
        res = run(candidates, BRIEF)
        ids = [b.poi_id for b in res.day.blocks]
        assert "NAR1" not in ids, "营业窗口放不下的景点应被跳过"
        assert "M1" in ids and len(ids) >= 3, "跳过后其余景点照常排入"

    def test_delayed_start_waits_for_opening(self):
        """到达早于开门 → 推迟开始（等待开门），块整体落在营业区间内。"""
        late_open = make_poi("LATE1", "晚开门馆", "museum", rating=4.9,
                             open_hours="10:00-18:00")
        res = run([late_open], BRIEF)
        first = res.day.blocks[0]
        assert minute(first) == (10 * 60, 10 * 60 + 120), \
            f"应 10:00 开门起排 120 分钟，实际 {first.start}-{first.end}"

    def test_unverified_hours_not_blocked(self):
        """无营业时间（unverified）→ 不拦，9:00 正常起排（§12 宁可将就）。"""
        res = run(make_candidates(), BRIEF)
        sights = [b for b in res.day.blocks
                  if b.poi_id not in {"R1", "R2", "R3"}]
        assert sights and minute(sights[0])[0] == 9 * 60


class TestKidTrip:
    def test_kid_caps_travel_and_sights(self):
        """带 6 岁娃：景点 ≤3；移动上限只约束景点，午/晚餐不会被砍（2026-12-21）。"""
        from app.models.brief import Party
        brief = PlanningBrief(city="西安", days=1,
                              party=Party(adults=2, children=1, child_ages=[6]))
        res = run(make_candidates(), brief, route_kw={"near_minutes": 40})
        sights = [b for b in res.day.blocks if not b.poi_id.startswith("R")]
        meals = [b for b in res.day.blocks if b.poi_id.startswith("R")]
        assert len(sights) <= 3
        sight_travel = sum(b.travel_from_prev.minutes or 0
                           for b in sights if b.travel_from_prev)
        assert sight_travel <= 60, f"景点间移动 {sight_travel}min 超过亲子上限 60min"
        # 去餐厅的路把总移动推到 80min，也不能拿"不吃晚饭"来省
        assert len(meals) == 2

    def test_early_finish_at_15_still_gets_dinner(self):
        """真机回归（2026-12-21）：景点排完才 15:00，到不了 16:30 的晚餐触发线，
        旧逻辑一天只有午饭；现在按饭点补排晚餐。"""
        from app.models.brief import Party
        brief = PlanningBrief(city="西安", days=1,
                              party=Party(adults=2, children=1, child_ages=[6]))
        pois = [
            make_poi("M1", "西安碑林博物馆", "museum", rating=4.9),
            make_poi("P1", "开元公园", "park", rating=4.7),
            make_poi("P2", "西安奥体中央公园", "park", rating=4.5),
            make_poi("R1", "西域娜依餐厅", "restaurant", rating=4.6, price_avg=60.0),
            make_poi("R2", "鼓楼清真餐厅", "restaurant", rating=4.4, price_avg=70.0),
        ]
        res = run(pois, brief, route_kw={"near_minutes": 20})
        meals = [b for b in res.day.blocks if b.poi_id.startswith("R")]
        assert len(meals) == 2, [(b.poi_id, str(b.start), str(b.end))
                                 for b in res.day.blocks]
        dinner = max(meals, key=lambda b: minute(b)[0])
        assert minute(dinner)[0] >= 16 * 60 + 30
        assert not any("控制儿童" in w for w in res.day.warnings)

    def test_no_meal_candidate_warning(self):
        """候选里没有餐厅 → 行程照出，加 warning，不阻塞。"""
        no_meal = [p for p in make_candidates() if not p.poi_id.startswith("R")]
        res = run(no_meal, BRIEF)
        assert res.day.blocks, "无餐厅不应阻塞行程"
        assert any("餐厅" in w for w in res.day.warnings)

    def test_warnings_not_spammed(self):
        """每种降级警告最多出现一次——失败不重试，重试只会刷屏（真实链路教训）。"""
        from app.models.brief import Party
        brief = PlanningBrief(city="西安", days=1,
                              party=Party(adults=2, children=1, child_ages=[6]))
        res = run(make_candidates(), brief, route_kw={"near_minutes": 40})
        for w in set(res.day.warnings):
            assert res.day.warnings.count(w) == 1, f"警告重复: {w}"
