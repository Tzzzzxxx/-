"""_safe_brief 单测：真实 LLM（deepseek）输出不可信，各种脏形态都要接得住。
背景：2026-10-30 首次切 deepseek 实测炸出——prompt 要求"未提及填 null"，
模型返回 party={"adults": null, "children": null}，原样传 Pydantic 直接 ValidationError。
mock 模式从不产生这种形态，所以评测全绿也没测到——真实 LLM 输出必须有独立测试。"""
from app.graph.nodes import _safe_brief
from app.models.brief import Party


def test_party_with_null_values_dropped():
    """party 全是 null → 整个丢弃，回落到默认 Party()（merge 会跳过默认值）。"""
    brief = _safe_brief({"city": "拉萨", "party": {"adults": None, "children": None}})
    assert brief.city == "拉萨"
    assert brief.party.adults == 1 and brief.party.children == 0


def test_party_partial_null_keeps_valid_fields():
    """party 部分字段 null → 只保留有效的（children=2 是真信息）。"""
    brief = _safe_brief({"party": {"adults": None, "children": 2, "child_ages": None}})
    assert brief.party == Party(adults=1, children=2, child_ages=[])


def test_party_not_dict_ignored():
    """party 不是 dict（模型抽风给了字符串）→ 忽略，回落默认。"""
    brief = _safe_brief({"party": "两个人"})
    assert brief.party.adults == 1 and brief.party.children == 0


def test_unknown_fields_and_none_scalars_dropped():
    """多余字段丢弃；标量 null 也丢弃。"""
    brief = _safe_brief({"city": "成都", "weather": "晴天", "days": None, "hack": "x"})
    assert brief.city == "成都"
    assert not hasattr(brief, "weather")
    assert brief.days is None


def test_days_clamped():
    brief = _safe_brief({"days": 99})
    assert brief.days == 7
