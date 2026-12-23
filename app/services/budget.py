# 费用估算：把人均单价换算成整单花费，并和预算比对。
#
# 为什么单独一层：scheduler 只按"一个人"累加 price_avg —— 它不知道几个人
# 出行，也不该管预算。乘人数、分类目、和 budget 比对都属于"预算口径"，
# 集中在这里算一次，避免 nodes / chat / 前端各自乘一遍、各自算错。
#
# 口径（写死在注释里，因为这是最容易骗人的一块）：
#   tickets / meals 乘人数；
#   intercity 是用户口述的大交通，不再乘人数；
#   住宿：有真实房价（SerpApi 查询 / 用户手填）才计入，= 每间夜价 × 房间数 × 晚数；
#         没有就写进 excluded，绝不编一个房价数字。

from app.models.brief import Party
from app.models.plan import CostBreakdown


def estimate(*, tickets_unit: float | None, meals_unit: float | None,
             party: Party, intercity_cost: float | None,
             budget: float | None,
             lodging_total: float | None = None,
             lodging_cap: float | None = None,
             lodging_unpriced: int = 0,
             intercity_unpriced: bool = False) -> CostBreakdown:
    """tickets_unit / meals_unit 是**一个成人**的合计（跨天已累加）。

    人数口径 adults + children，儿童按全价：高德不返回儿童票，
    按半价或免费都是编的，全价至少不低估。

    lodging_total 只有在真的拿到房价时才给（高德不返回，可由用户手填
    或主动选择参考价估算，见 services/hotel_estimate.py）。
    lodging_cap 是"每间夜还能花多少"，纯由预算倒推，不含任何房价猜测。
    lodging_unpriced 是有住宿安排但没有房价的晚数：部分有价时不能把缺口
    吞掉，excluded 里要写清还有几晚没进总价。
    """
    n = max(1, party.adults + party.children)
    tickets = round(tickets_unit * n, 2) if tickets_unit is not None else None
    meals = round(meals_unit * n, 2) if meals_unit is not None else None
    parts = [v for v in (tickets, meals, lodging_total, intercity_cost)
             if v is not None]
    total = round(sum(parts), 2) if parts else None
    # over 只在确实超了才给值：None 的语义是"没超或无法判断"，不是"超了 0 元"
    over = (round(total - budget, 2)
            if total is not None and budget and total > budget else None)

    excluded: list[str] = []
    if lodging_total is None:
        # 没算进总价就必须说出来。写"无房价数据"而不是"住宿"——
        # 后者会让用户以为是漏了，前者说明是数据源缺失、且我们给了每间夜预算
        excluded.append("住宿（无房价数据）")
    elif lodging_unpriced > 0:
        # 部分晚有价：合计只含了有价的那几晚，缺口必须写明，否则会被读成"住宿全包"
        excluded.append(f"住宿（{lodging_unpriced} 晚无房价数据）")
    if tickets is None:
        excluded.append("门票（无价格数据）")
    if meals is None:
        excluded.append("餐饮（无价格数据）")
    if intercity_unpriced:
        # 用户说了从外地来（高铁/飞机/自驾）但没报花费：不能默认大交通 0 元，
        # 否则"预算剩余"看起来还很多，其实长途车票没算进去。
        excluded.append("大交通（未报价格）")
    return CostBreakdown(
        party_size=n, tickets=tickets, meals=meals, lodging=lodging_total,
        lodging_cap=lodging_cap, intercity=intercity_cost,
        total=total, budget=budget, over=over, excluded=excluded)


def restate_lodging(cost: CostBreakdown, *, lodging_total: float | None,
                    unpriced_nights: int = 0) -> CostBreakdown:
    """用户手填/清除房价后，只重算"住宿"相关的口径：住宿合计、总价、超支、缺口清单。

    门票/餐饮/大交通已经是乘过人数的总价，原样沿用（不再除回人均再乘人数，
    避免来回 round 的误差）。excluded 里旧的住宿条目先摘掉，再按新状态重写。
    """
    parts = [v for v in (cost.tickets, cost.meals, lodging_total, cost.intercity)
             if v is not None]
    total = round(sum(parts), 2) if parts else None
    over = (round(total - cost.budget, 2)
            if total is not None and cost.budget and total > cost.budget else None)
    excluded = [x for x in cost.excluded if not x.startswith("住宿")]
    if lodging_total is None:
        excluded.insert(0, "住宿（无房价数据）")
    elif unpriced_nights > 0:
        excluded.insert(0, f"住宿（{unpriced_nights} 晚无房价数据）")
    return cost.model_copy(update={
        "lodging": lodging_total, "total": total, "over": over,
        "excluded": excluded,
    })


def restate_intercity(cost: CostBreakdown, *, intercity_cost: float | None,
                      unpriced: bool = False) -> CostBreakdown:
    """用户填报/清除大交通票价后，只重算"大交通"相关的口径。

    大交通是整单价（不乘人数），口径与 estimate() 一致：
    给了价就直接加进总额；清除后若确实是外地来（intercity 已知）就恢复
    "大交通（未报价格）"缺口，不能让预算余量虚高。
    """
    parts = [v for v in (cost.tickets, cost.meals, cost.lodging, intercity_cost)
             if v is not None]
    total = round(sum(parts), 2) if parts else None
    over = (round(total - cost.budget, 2)
            if total is not None and cost.budget and total > cost.budget else None)
    excluded = [x for x in cost.excluded if not x.startswith("大交通")]
    if unpriced:
        excluded.append("大交通（未报价格）")
    return cost.model_copy(update={
        "intercity": intercity_cost, "total": total, "over": over,
        "excluded": excluded,
    })
