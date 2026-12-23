"""指代消解（resolve_reference）测试。

背景（2026-11-05 用户实测）：先问"介绍一下计划内的第三个地点"，系统答"孙厝步行街"，
接着说"他有多少年历史了"——系统却答成了鼓浪屿。根因不是模型笨，是
classify_intent / explain / search_reply 三个节点都只读 messages[-1]，
"他"的先行词在上一轮，全丢了；search_reply 抽不出关键词就回落成
["景点"] + brief.city，查回评分最高的鼓浪屿，再被数字审计"合法"背出来。
"""
from datetime import datetime as _dt

import pytest
from langchain_core.messages import AIMessage, HumanMessage

import app.graph.nodes as nodes
from app.graph.build import route_entry
from app.graph.nodes import (
    PlanningBrief,
    classify_intent,
    resolve_reference,
    search_reply,
)
from app.models.facts import Poi


def _poi(name: str) -> Poi:
    return Poi(poi_id=f"id-{name}", name=name, category="viewpoint",
               raw_typecode="景点", location=(118.1, 24.4), rating=4.6,
               price_avg=None, open_hours=None, address=f"{name}路1号",
               fetched_at=_dt(2026, 11, 5, 9, 0))


def _state(msgs: list, candidates: list | None = None,
           brief: PlanningBrief | None = None) -> dict:
    return {"messages": msgs, "candidates": candidates or [],
            "brief": brief or PlanningBrief(city="厦门", days=1), "plan": None}


# ---------- 消解本身 ----------

def test_pronoun_resolved_from_last_ai_reply():
    """用户原话复现：第三个地点 → "他有多少年历史了" → 必须指向孙厝步行街，
    而不是让下游按"景点"泛搜回评分最高的鼓浪屿。"""
    msgs = [
        HumanMessage(content="介绍一下计划内的第三个地点"),
        AIMessage(content="第三个地点是孙厝步行街，第一天下午两点到三点半。"),
        HumanMessage(content="他有多少年历史了"),
    ]
    out = resolve_reference(_state(msgs, [_poi("孙厝步行街"),
                                          _poi("鼓浪屿风景名胜区")]))
    assert out["resolved_reference"] == "孙厝步行街"
    assert "孙厝步行街" in out["resolved_question"]
    # 用户原话必须保留在前，消解只是追加注记
    assert out["resolved_question"].startswith("他有多少年历史了")


def test_multiple_entities_takes_first_mention():
    """上一条 AI 提到多个地点时取第一个——回答通常以焦点对象开头。"""
    msgs = [AIMessage(content="孙厝步行街是第三个点，之后还可以顺路去鼓浪屿风景名胜区。"),
            HumanMessage(content="它的门票多少")]
    out = resolve_reference(_state(msgs, [_poi("孙厝步行街"),
                                          _poi("鼓浪屿风景名胜区")]))
    assert out["resolved_reference"] == "孙厝步行街"


def test_explicit_name_skips_resolution():
    """已经点名（含简称）就不该再猜。"""
    msgs = [HumanMessage(content="鼓浪屿有多少年历史了")]
    out = resolve_reference(_state(msgs, [_poi("鼓浪屿风景名胜区")]))
    assert out["resolved_reference"] is None
    assert out["resolved_question"] == "鼓浪屿有多少年历史了"


def test_no_focus_when_last_ai_has_no_place():
    """上一条 AI 在追问天数，没有地点焦点 → 保持原样，不许瞎猜。"""
    msgs = [AIMessage(content="玩几天、哪天出发、从哪个城市走？"),
            HumanMessage(content="他有多少年历史了")]
    out = resolve_reference(_state(msgs, [_poi("孙厝步行街")]))
    assert out["resolved_reference"] is None


def test_itinerary_question_not_resolved():
    """"这个行程安排合理吗"里的"这个"是限定语，问的是行程结构，不是指代某个地点。"""
    msgs = [AIMessage(content="第三个地点是孙厝步行街"),
            HumanMessage(content="这个行程安排合理吗")]
    out = resolve_reference(_state(msgs, [_poi("孙厝步行街")]))
    assert out["resolved_reference"] is None


def test_no_facts_means_no_resolution():
    """还没采到任何 POI（行程未生成）时没有可用的先行词候选。"""
    msgs = [AIMessage(content="第三个地点是孙厝步行街"),
            HumanMessage(content="他有多少年历史了")]
    out = resolve_reference(_state(msgs, []))
    assert out["resolved_reference"] is None


def test_route_entry_goes_through_resolver():
    """入口必须经过消解层再分类——否则下游又只能看到孤立的一句代词。"""
    assert route_entry({"brief": PlanningBrief()}) == "resolve_reference"


# ---------- 下游消费者 ----------

@pytest.mark.anyio
async def test_resolved_pronoun_fact_seek_goes_search_ask(monkeypatch):
    """已有明确先行词 + 问的是资料（历史/门票/几点）→ 现查，不再花 LLM 分类。
    这类消息没有地点名，原先必然分错。"""
    async def boom(system, user):
        raise AssertionError("有先行词又问资料，不该再调 LLM 分类")

    monkeypatch.setattr(nodes, "chat_json", boom)
    out = await classify_intent({
        "messages": [HumanMessage(content="他有多少年历史了")],
        "brief": PlanningBrief(city="厦门", days=1),
        "resolved_question": "他有多少年历史了（指：孙厝步行街）",
        "resolved_reference": "孙厝步行街",
    })
    assert out["intent"] == "search_ask"


@pytest.mark.anyio
async def test_plain_fact_seek_without_pronoun_still_uses_llm(monkeypatch):
    """没发生消解的普通问句不受新守卫影响（零回归面）。"""
    async def fake_chat_json(system, user):
        return {"intent": "ask"}

    monkeypatch.setattr(nodes, "chat_json", fake_chat_json)
    out = await classify_intent({
        "messages": [HumanMessage(content="鼓浪屿门票多少钱")],
        "brief": PlanningBrief(city="厦门", days=1),
        "resolved_reference": None,
    })
    assert out["intent"] == "ask"


@pytest.mark.anyio
async def test_search_reply_queries_with_resolved_question(monkeypatch):
    """查询抽取必须拿到消解后的问题，否则关键词抽不出来又回落成"景点"。"""
    seen = {}

    async def fake_chat_json(system, user):
        if "搜索查询构造器" in system:
            seen["query"] = user
            return {"city": "厦门", "keywords": ["孙厝步行街"]}
        return {"intro": "孙厝步行街是厦门老街区，适合下午慢慢逛，周边小吃多。"}

    async def fake_search(city, keywords, **kw):
        assert keywords == ["孙厝步行街"]
        return [_poi("孙厝步行街")]

    monkeypatch.setattr(nodes, "chat_json", fake_chat_json)
    monkeypatch.setattr(nodes, "search_poi", fake_search)

    out = await search_reply({
        "messages": [HumanMessage(content="他有多少年历史了")],
        "brief": PlanningBrief(city="厦门", days=1),
        "resolved_question": "他有多少年历史了（指：孙厝步行街）",
        "resolved_reference": "孙厝步行街",
    })
    assert "孙厝步行街" in seen["query"]
    assert out["messages"][0].content


# ---------- 增量修改后的焦点（2026-12-21 实测：换了餐厅后问“这个餐厅”） ----------

def _one_block_plan(poi_id: str):
    from app.models.plan import Block, DayPlan, TripPlan
    return TripPlan(version=2, brief_snapshot=PlanningBrief(city="西安", days=1),
                    days=[DayPlan(date=None, weather=None, blocks=[
                        Block(start=__import__("datetime").time(17, 0),
                              end=__import__("datetime").time(18, 0),
                              poi_id=poi_id, travel_from_prev=None, reason="")])])


def test_last_focus_beats_old_name_in_patch_summary():
    """刚把餐厅换成新店，问“这个餐厅有什么招牌菜”→ 必须指新店，
    不能指 AI 确认文案里排在前面的旧店名。"""
    old, new = _poi("伊品羊清真餐厅"), _poi("鼓楼清真餐厅")
    msgs = [
        HumanMessage(content="第一天晚上换个餐厅"),
        AIMessage(content="已修改，现在是 v2。第1天 17:00：伊品羊清真餐厅 → 鼓楼清真餐厅。其余天没动。"),
        HumanMessage(content="这个餐厅有什么招牌菜"),
    ]
    st = _state(msgs, [old, new])
    st["plan"] = _one_block_plan(new.poi_id)
    st["last_focus"] = new.poi_id
    out = resolve_reference(st)
    assert out["resolved_reference"] == "鼓楼清真餐厅"
    assert "鼓楼清真餐厅" in out["resolved_question"]
    assert "伊品羊清真餐厅" not in out["resolved_question"]


def test_last_focus_ignored_after_it_leaves_the_plan():
    """last_focus 只在它还留在当前行程里时生效——重新规划/再换走后不能瞎指。"""
    old, new = _poi("伊品羊清真餐厅"), _poi("鼓楼清真餐厅")
    msgs = [
        AIMessage(content="已修改，现在是 v2。第1天 17:00：伊品羊清真餐厅 → 鼓楼清真餐厅。其余天没动。"),
        HumanMessage(content="这个餐厅有什么招牌菜"),
    ]
    st = _state(msgs, [old, new])
    st["plan"] = _one_block_plan(old.poi_id)   # 新店已不在当前行程
    st["last_focus"] = new.poi_id
    out = resolve_reference(st)
    assert out["resolved_reference"] == "伊品羊清真餐厅"   # 退回扫文案的旧逻辑


def test_patched_focus_points_to_replacement_poi():
    """patch 成功后写入的新焦点 = 换来的那个新点。"""
    from app.graph.nodes import _patched_focus
    a, b = _poi("伊品羊清真餐厅"), _poi("鼓楼清真餐厅")
    assert _patched_focus(_one_block_plan(a.poi_id), _one_block_plan(b.poi_id)) == b.poi_id


@pytest.mark.anyio
async def test_resolved_dish_question_goes_ask_explain(monkeypatch):
    """“这个餐厅有什么招牌菜”消解成功后直接走 explain（ask），不再让分类器猜。"""
    async def boom(system, user):
        raise AssertionError("消解出餐厅且问的是菜品/评价，不该再调 LLM 分类")

    monkeypatch.setattr(nodes, "chat_json", boom)
    out = await classify_intent({
        "messages": [HumanMessage(content="这个餐厅有什么招牌菜")],
        "brief": PlanningBrief(city="西安", days=1),
        "resolved_question": "这个餐厅有什么招牌菜（指：鼓楼清真餐厅）",
        "resolved_reference": "鼓楼清真餐厅",
    })
    assert out["intent"] == "ask"
