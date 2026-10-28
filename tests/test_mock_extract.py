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
