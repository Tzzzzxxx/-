# 费用口径测试（2026-11-15）：把"一个人"的单价换算成整单花费。
#
# 为什么单独测：这是唯一乘人数的地方，乘错了不会报错——只会给出一个
# 看起来很合理的小数字（3 人出行显示 1 人的钱），所以必须锁住口径：
#   门票/餐饮 × 人数；大交通不乘（整单价格）；无数据 = None，不许写 0。

from app.models.brief import Party
from app.services.budget import estimate, restate_lodging


def _party(adults=1, children=0):
    return Party(adults=adults, children=children)


def test_multiplies_by_party_size():
    c = estimate(tickets_unit=100, meals_unit=60,
                 party=_party(2, 1), intercity_cost=None, budget=None)
    assert c.party_size == 3
    assert c.tickets == 300
    assert c.meals == 180
    assert c.total == 480


def test_intercity_not_multiplied():
    """大交通是整单价格，乘人数会翻倍。"""
    c = estimate(tickets_unit=100, meals_unit=None,
                 party=_party(3, 0), intercity_cost=500, budget=None)
    assert c.intercity == 500
    assert c.total == 800


def test_missing_class_stays_none_not_zero():
    """没有价格数据必须是 None（事实层铁律），不能写 0 冒充。"""
    c = estimate(tickets_unit=None, meals_unit=60,
                 party=_party(2, 0), intercity_cost=None, budget=None)
    assert c.tickets is None
    assert c.total == 120
    assert any("门票" in x for x in c.excluded)


def test_nothing_known_total_none():
    c = estimate(tickets_unit=None, meals_unit=None,
                 party=_party(2, 0), intercity_cost=None, budget=None)
    assert c.total is None
    assert c.over is None


def test_over_budget():
    c = estimate(tickets_unit=200, meals_unit=100,
                 party=_party(2, 0), intercity_cost=None, budget=500)
    assert c.total == 600
    assert c.over == 100


def test_within_budget_over_is_none():
    """没超预算时 over 必须是 None，不能是 0 或负数（否则前端会显示"超 0 元"）。"""
    c = estimate(tickets_unit=100, meals_unit=50,
                 party=_party(2, 0), intercity_cost=None, budget=500)
    assert c.total == 300
    assert c.over is None


def test_lodging_always_excluded():
    """住宿没有房价数据源，必须显式出现在 excluded 里——静默省略会让人以为算过了。

    2026-11-15 实测高德对住宿类目不返回 cost，所以这条是常态而非异常。
    文案要写清"无房价数据"，否则用户会以为是我们漏算了。
    """
    c = estimate(tickets_unit=100, meals_unit=50,
                 party=_party(1, 0), intercity_cost=None, budget=None)
    assert any(x.startswith("住宿") for x in c.excluded)
    assert "无房价数据" in next(x for x in c.excluded if x.startswith("住宿"))


def test_lodging_cap_is_pure_budget_math():
    """每间夜预算只由预算倒推，不掺任何房价猜测。"""
    c = estimate(tickets_unit=100, meals_unit=50, party=_party(2, 0),
                 intercity_cost=None, budget=2000, lodging_cap=450)
    assert c.lodging_cap == 450
    assert c.lodging is None          # 没有房价就不进总价
    assert c.total == 300             # 300 = (100+50) × 2 人


def test_lodging_known_is_counted_and_not_excluded():
    """有真实房价（SerpApi 查询 / 用户手填）→ 住宿进总价，excluded 不再报缺口。"""
    c = estimate(tickets_unit=100, meals_unit=50, party=_party(2, 0),
                 intercity_cost=None, budget=3000,
                 lodging_total=600, lodging_cap=450)
    assert c.tickets == 200 and c.meals == 100
    assert c.lodging == 600
    assert c.total == 900
    assert c.over is None
    assert not any(x.startswith("住宿") for x in c.excluded)


def test_lodging_partial_discloses_unpriced_nights():
    """部分晚有价时，缺口必须写明；不能让人以为住宿全包了。"""
    c = estimate(tickets_unit=100, meals_unit=None, party=_party(1, 0),
                 intercity_cost=None, budget=None,
                 lodging_total=320, lodging_cap=500, lodging_unpriced=1)
    assert c.lodging == 320
    assert c.total == 420
    assert "住宿（1 晚无房价数据）" in c.excluded


def test_intercity_unpriced_is_disclosed():
    """说了从外地来但没报票价：大交通是缺口，必须写出来，不能默认 0 元。"""
    c = estimate(tickets_unit=100, meals_unit=50, party=_party(1, 0),
                 intercity_cost=None, budget=3000, intercity_unpriced=True)
    assert "大交通（未报价格）" in c.excluded
    c2 = estimate(tickets_unit=100, meals_unit=50, party=_party(1, 0),
                  intercity_cost=None, budget=3000)
    assert not any("大交通" in x for x in c2.excluded)


def test_restate_lodging_updates_total_and_over():
    """手填/清除房价后：只重算住宿与总价/超支/缺口，门票餐饮大交通原样沿用。"""
    c = estimate(tickets_unit=100, meals_unit=None, party=_party(1, 0),
                 intercity_cost=500, budget=1000)
    assert c.total == 600 and c.lodging is None

    c2 = restate_lodging(c, lodging_total=300, unpriced_nights=0)
    assert c2.lodging == 300 and c2.total == 900 and c2.over is None
    assert not any(x.startswith("住宿") for x in c2.excluded)

    c3 = restate_lodging(c2, lodging_total=700, unpriced_nights=0)
    assert c3.total == 1300 and c3.over == 300

    c4 = restate_lodging(c3, lodging_total=None, unpriced_nights=0)
    assert c4.lodging is None and c4.total == 600 and c4.over is None
    assert "住宿（无房价数据）" in c4.excluded


def test_restate_intercity_updates_total_and_excluded():
    """用户填报/口述大交通票价后：总价加上整单票价、缺口摘掉；清除则恢复缺口。"""
    from app.services.budget import restate_intercity

    c = estimate(tickets_unit=100, meals_unit=50, party=_party(2, 0),
                 intercity_cost=None, budget=3000, intercity_unpriced=True)
    assert c.total == 300 and "大交通（未报价格）" in c.excluded

    c2 = restate_intercity(c, intercity_cost=1200)
    assert c2.intercity == 1200 and c2.total == 1500
    assert not any(x.startswith("大交通") for x in c2.excluded)

    c3 = restate_intercity(c2, intercity_cost=None, unpriced=True)
    assert c3.intercity is None and c3.total == 300
    assert "大交通（未报价格）" in c3.excluded

    c4 = restate_intercity(c2, intercity_cost=3000)
    assert c4.total == 3300 and c4.over == 300
