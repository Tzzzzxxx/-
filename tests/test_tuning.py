# M2-4 参数调优的验收测试（TASKS.md：至少一组参数约束满足率高于 M1 基线）
#
# 这些测试让调参结果成为永久回归：以后谁改坏排序权重，CI 直接红。
# 全部离线：合成 POI 池 + 固定天气，不碰网络。

from app.config import settings
from app.models.brief import Party, PlanningBrief
from app.services.ranker import RankParams, rank
from tests.eval.constraints import evaluate
from tests.eval.pool import ANCHOR, POOL, load_cases
from tests.eval.tune import PROFILES, run_profile


def _rank_for(brief, params):
    return rank(POOL, brief, anchor=ANCHOR, params=params)


class TestConfig:
    def test_weights_sum_to_one(self):
        """加权权重和必须为 1，否则分数尺度漂移（调参时最容易犯的错）。"""
        p = RankParams.from_settings()
        assert abs(p.w_pref + p.w_quality + p.w_proximity
                   + p.w_novelty + p.w_budget - 1.0) < 1e-9

    def test_tuned_kid_boost_is_active_default(self):
        """调优结果必须生效在配置默认值里（否则 tuning.md 与线上行为脱节）。"""
        assert RankParams.from_settings().kid_boost == 0.7


class TestKidBoost:
    def test_kid_boost_changes_kid_order_attribution(self):
        """归因测试：带娃没提兴趣时，boost=0 头部是酒吧/餐厅，boost=0.7 变亲子类目。"""
        brief = PlanningBrief(city="西安", days=1,
                              party=Party(adults=2, children=1, child_ages=[6]))
        base = _rank_for(brief, RankParams()).ranked[:5]
        tuned = _rank_for(brief, RankParams(kid_boost=0.7)).ranked[:5]
        assert any(p.category == "bar" for p in base), "基线应被高分酒吧挤占头部"
        assert all(p.category in ("museum", "park") for p in tuned), \
            "加成后头部应全是亲子类目"

    def test_kid_boost_does_not_touch_non_kid(self):
        """隔离性：不带娃时 boost 不改变排序（乘法只对 children>0 生效）。"""
        brief = PlanningBrief(city="西安", days=1, interests=["美食"])
        a = [p.poi_id for p in _rank_for(brief, RankParams()).ranked]
        b = [p.poi_id for p in _rank_for(brief, RankParams(kid_boost=0.7)).ranked]
        assert a == b


class TestTuningAcceptance:
    def test_tuned_beats_baseline(self):
        """M2-4 核心验收：至少一组参数的约束满足率高于 M1 基线。"""
        rates = {name: run_profile(p)[0] for name, p in PROFILES.items()}
        best_non_baseline = max(r for n, r in rates.items() if n != "A-基线")
        assert best_non_baseline > rates["A-基线"], rates

    def test_baseline_fails_kid_cases_for_the_right_reason(self):
        """基线的失败必须集中在儿童适宜（调参才有明确靶子），而非别的约束塌了。"""
        _, _, detail = run_profile(PROFILES["A-基线"])
        assert detail, "基线必须有失败 case，否则没有调优空间"
        for cid, violations in detail.items():
            assert violations == ["儿童适宜"], (cid, violations)


class TestM2CompletionFlag:
    def test_same_query_two_briefs_different_order_attributable(self):
        """M2 完成标志：同一候选池，两套偏好产出不同排序，且差异可归因到偏好项。"""
        kid = PlanningBrief(city="西安", days=1, interests=["亲子"])
        food = PlanningBrief(city="西安", days=1, interests=["美食"])
        kid_top3 = [p.poi_id for p in _rank_for(kid, RankParams()).ranked[:3]]
        food_top3 = [p.poi_id for p in _rank_for(food, RankParams()).ranked[:3]]
        assert kid_top3 != food_top3
        # 归因：亲子偏好头部是 museum/park，美食偏好头部是 restaurant/street
        kid_pois = {p.poi_id: p for p in POOL}
        assert all(kid_pois[i].category in ("museum", "park") for i in kid_top3)
        assert all(kid_pois[i].category in ("restaurant", "street") for i in food_top3)


class TestEvalSanity:
    def test_30_cases_all_evaluated(self):
        assert len(load_cases()) == 30
        assert len(POOL) >= 30

    def test_rainy_day_indoor_boosted(self):
        """雨天 ×1.30 乘法修正仍在生效（防调参改坏 M1-4 的行为）。"""
        brief = PlanningBrief(city="西安", days=1, interests=["自然"])
        from tests.eval.pool import _w
        sunny = [p.poi_id for p in
                 _rank_for(brief, RankParams()).ranked]
        rainy = [p.poi_id for p in
                 rank(POOL, brief, weather=_w("rainy"), anchor=ANCHOR,
                      params=RankParams()).ranked]
        assert sunny != rainy
