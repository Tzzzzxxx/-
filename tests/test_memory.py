# M2-1 偏好记忆单元测试（全离线：tmp SQLite，不碰网络不碰图）

import asyncio
from datetime import date, datetime, timedelta

from app.models.brief import PlanningBrief
from app.store.memory import (
    MIN_WEIGHT,
    PreferenceStore,
    apply_preferences,
    tags_from_brief,
)


def make_store(tmp_path):
    return PreferenceStore(str(tmp_path / "test.db"))


class TestScoring:
    def test_single_hit_below_threshold(self, tmp_path):
        """单次命中（weight=1.0）不过召回门槛——'稳定偏好'必须重复出现。"""
        store = make_store(tmp_path)
        asyncio.run(store.record_hits(["interest:亲子"]))
        prefs = asyncio.run(store.top_k())
        assert prefs == []

    def test_double_hit_recalled(self, tmp_path):
        """两次命中 → 1 + 0.9*1 = 1.9 ≥ MIN_WEIGHT，召回成功（验收场景）。"""
        store = make_store(tmp_path)
        for _ in range(2):
            asyncio.run(store.record_hits(["interest:亲子", "pace:relaxed"]))
        prefs = asyncio.run(store.top_k())
        tags = {p["tag"] for p in prefs}
        assert {"interest:亲子", "pace:relaxed"} <= tags
        by_tag = {p["tag"]: p["weight"] for p in prefs}
        assert by_tag["interest:亲子"] >= MIN_WEIGHT

    def test_decay_by_recency(self, tmp_path):
        """半衰期遗忘：很久以前的偏好有效权重衰减，跌破门槛就不再召回。"""
        store = make_store(tmp_path)
        old = date.today() - timedelta(days=60)  # 60 天 ≈ 4 个半衰期
        asyncio.run(store.record_hits(["interest:亲子"], now=old))
        asyncio.run(store.record_hits(["interest:亲子"], now=old))
        # 两次命中存在，但都发生在 60 天前
        prefs = asyncio.run(store.top_k(now=datetime.now()))
        assert prefs == [], "60 天前的两次命中应衰减到门槛之下"


class TestApply:
    def test_fill_empty_fields(self):
        """验收场景：第三次只说「成都2天」，历史偏好自动带出亲子+relaxed。"""
        brief = PlanningBrief(city="成都", days=2)
        prefs = [{"tag": "interest:亲子", "weight": 1.9},
                 {"tag": "pace:relaxed", "weight": 1.9}]
        hits = asyncio.run(apply_preferences(brief, prefs))
        assert brief.interests == ["亲子"]
        assert brief.pace == "relaxed"
        assert set(hits) == {"interest:亲子", "pace:relaxed"}

    def test_memory_never_overrides_current_instruction(self, tmp_path):
        """铁律：本次明说的需求 > 历史偏好。用户本次说了 packed，记忆的 relaxed 不许盖。"""
        brief = PlanningBrief(city="成都", days=2, pace="packed")
        prefs = [{"tag": "pace:relaxed", "weight": 1.9}]
        hits = asyncio.run(apply_preferences(brief, prefs))
        assert brief.pace == "packed"
        assert hits == [], "被当前指令压制的偏好不应记为生效"

    def test_append_interests_without_dropping(self):
        """interests 是追加不是替换：本次说了美食，历史亲子补进来，美食保留。"""
        brief = PlanningBrief(city="成都", days=2, interests=["美食"])
        prefs = [{"tag": "interest:亲子", "weight": 1.9}]
        asyncio.run(apply_preferences(brief, prefs))
        assert brief.interests == ["美食", "亲子"]

    def test_no_duplicate_when_already_stated(self):
        """用户本次已经说了亲子 → 记忆不重复追加，也不算生效。"""
        brief = PlanningBrief(city="成都", days=2, interests=["亲子"])
        prefs = [{"tag": "interest:亲子", "weight": 1.9}]
        hits = asyncio.run(apply_preferences(brief, prefs))
        assert brief.interests == ["亲子"]
        assert hits == []


class TestTagMapping:
    def test_tags_from_brief(self):
        brief = PlanningBrief(interests=["亲子", "美食"], pace="relaxed")
        assert set(tags_from_brief(brief)) == {
            "interest:亲子", "interest:美食", "pace:relaxed"}

    def test_empty_brief_no_tags(self):
        assert tags_from_brief(PlanningBrief()) == []
