# mock 抽取器回归（2026-10-28 用户实测踩坑后补）：
# 「不是说了三天吗」抽不出天数 → 追问两次；「2000以内」抽不出预算。
# 这些 case 全部钉死，防止再退化。
from app.llm import _mock_extract


def test_days_chinese_numeral_in_question():
    # 用户反问句里的天数也要命中（当时就是这条漏了导致追问两次）
    assert _mock_extract("不是说了三天吗")["days"] == 3


def test_days_two():
    assert _mock_extract("玩两天")["days"] == 2


def test_days_ten():
    assert _mock_extract("玩十天")["days"] == 10


def test_days_arabic():
    assert _mock_extract("玩5天")["days"] == 5


def test_budget_plain_with_nei():
    # 「2000以内」没有"预算"前缀，也要能抽（用户第一句话就这么说的）
    assert _mock_extract("2000以内")["budget"] == 2000.0


def test_budget_chinese_numeral():
    assert _mock_extract("预算两千")["budget"] == 2000.0


def test_budget_prefix_arabic():
    assert _mock_extract("预算3000")["budget"] == 3000.0


def test_city_days_budget_combo():
    out = _mock_extract("深圳玩3天，预算2000以内")
    assert out["city"] == "深圳"
    assert out["days"] == 3
    assert out["budget"] == 2000.0


def test_city_whitelist_anywhere():
    assert _mock_extract("去西安5天")["city"] == "西安"


def test_no_city_from_colloquial_prefix():
    # 反问句不能把"不是"之类口语词误抓成城市
    out = _mock_extract("不是说了三天吗")
    assert "city" not in out


def test_kids_chinese_count():
    out = _mock_extract("带两个小孩去北京")
    assert out["party"]["children"] == 2
    assert "亲子" in out["interests"]


# ---- 交通三项（2026-10-30 用户需求：交通方式与出发地要问出来）----

def test_transport_transit():
    assert _mock_extract("到了以后坐地铁")["transport"] == "transit"


def test_transport_drive():
    assert _mock_extract("到了打车")["transport"] == "drive"


def test_transport_walk():
    assert _mock_extract("全程步行")["transport"] == "walk"


def test_intercity_rail():
    out = _mock_extract("从广州坐高铁来深圳玩3天")
    assert out["intercity"] == "rail"
    assert out["origin"] == "广州"


def test_intercity_flight():
    assert _mock_extract("飞机过去西安")["intercity"] == "flight"


def test_intercity_drive():
    assert _mock_extract("自驾去南京")["intercity"] == "drive"


def test_origin_depart():
    assert _mock_extract("从西安出发去成都")["origin"] == "西安"


def test_origin_walk_phrase_leaves_destination_alone():
    """2026-12-20 实测：用户答"从广州走"，广州是出发地，不能当目的地。"""
    out = _mock_extract("从广州走")
    assert out.get("origin") == "广州"
    assert "city" not in out
    out = _mock_extract("去深圳玩3天，从广州走")
    assert out["city"] == "深圳" and out["origin"] == "广州"


def test_no_transport_when_unmentioned():
    out = _mock_extract("深圳玩3天")
    assert "transport" not in out
    assert "intercity" not in out
    assert "origin" not in out


def test_intercity_cost_when_user_states_price():
    out = _mock_extract("高铁800到西安")
    assert out["intercity_cost"] == 800.0


def test_intercity_cost_with_spent_word():
    out = _mock_extract("机票花了1500")
    assert out["intercity_cost"] == 1500.0


def test_intercity_cost_none_without_price():
    # 只说坐高铁没说钱 → 绝不估价
    out = _mock_extract("坐高铁去西安")
    assert "intercity_cost" not in out


def test_days_not_parsed_as_intercity_cost():
    # "高铁来深圳玩3天" 里的 3 是天数不是票价
    out = _mock_extract("从广州坐高铁来深圳玩3天")
    assert "intercity_cost" not in out
    assert out["days"] == 3


def test_guess_date_relative():
    from datetime import date
    from app.llm import guess_date

    today = date(2026, 12, 20)  # 周日
    assert guess_date("明天", today) == date(2026, 12, 21)
    assert guess_date("后天", today) == date(2026, 12, 22)
    assert guess_date("大后天", today) == date(2026, 12, 23)
    # 周日说"下周三"：周一为一周起点，下周一 12-21 → 周三 12-23
    assert guess_date("下周三", today) == date(2026, 12, 23)
    assert guess_date("周三", today) == date(2026, 12, 23)
    assert guess_date("12月25日", today) == date(2026, 12, 25)
    assert guess_date("深圳3天", today) is None
    assert _mock_extract("明天")["date_start"] == (
        __import__("datetime").date.today() + __import__("datetime").timedelta(days=1)).isoformat()


def test_extract_intercity_cost_patterns():
    """对话里报票价（整单）：多种口语都要认，预算/天数/日期不能被当票价。"""
    from app.llm import extract_intercity_cost

    assert extract_intercity_cost("高铁票1200") == 1200
    assert extract_intercity_cost("高铁票2个人一共1200元") == 1200
    assert extract_intercity_cost("高铁票2个人一共1200") == 1200
    assert extract_intercity_cost("往返高铁花了1500") == 1500
    assert extract_intercity_cost("从广州坐高铁来，预算3000") is None
    assert extract_intercity_cost("高铁来深圳玩3天") is None
    assert extract_intercity_cost("高铁12月出发") is None
