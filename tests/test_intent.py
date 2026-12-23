"""统一意图分类（classify_intent）与路由（route_after_classify）测试。
背景（2026-10-30 用户要求）：此前四条入口全是"修改分支失败后的逃生口"，
"你好/你是什么模型"也被拉回"想去哪个城市"——寒暄没有出口。"""
import pytest
from langchain_core.messages import HumanMessage

import app.graph.nodes as nodes
from app.graph.build import route_entry
from app.graph.nodes import (
    PlanningBrief,
    chitchat_reply,
    classify_intent,
    route_after_classify,
    search_reply,
)
from app.llm import LLMError


def _state(text: str, plan=None, brief=None) -> dict:
    return {"messages": [HumanMessage(content=text)], "plan": plan,
            "brief": brief or PlanningBrief()}


@pytest.mark.anyio
async def test_greeting_is_chitchat_without_llm():
    """寒暄走启发式，不花 LLM 调用。"""
    out = await classify_intent(_state("你好"))
    assert out["intent"] == "chitchat"


@pytest.mark.anyio
async def test_identity_question_is_chitchat():
    out = await classify_intent(_state("你是什么模型，你能干什么"))
    assert out["intent"] == "chitchat"


@pytest.mark.anyio
async def test_llm_intent_ask(monkeypatch):
    """LLM 分类出 ask → 路由进 explain。"""
    async def fake_chat_json(system, user):
        return {"intent": "ask"}

    monkeypatch.setattr(nodes, "chat_json", fake_chat_json)
    plan = object()  # 有行程即可，explain 节点自己处理类型
    out = await classify_intent(_state("介绍一下下一个地点", plan=plan))
    assert out["intent"] == "ask"
    assert route_after_classify({**out, "plan": plan}) == "explain"


@pytest.mark.anyio
async def test_llm_failure_falls_back_to_heuristics(monkeypatch):
    """LLM 挂掉 → 启发式兜底：介绍类 → ask；换城市 → new_trip。"""
    async def boom(system, user):
        raise LLMError("down")

    monkeypatch.setattr(nodes, "chat_json", boom)
    plan = object()
    out = await classify_intent(_state("介绍一下西藏博物馆", plan=plan))
    assert out["intent"] == "ask"
    out = await classify_intent(_state("重新规划，改去成都", plan=plan))
    assert out["intent"] == "new_trip"


def test_route_without_plan_forces_extract():
    """没有行程时 modify/ask 都进 extract（explain/patch 需要行程存在）。"""
    assert route_after_classify({"intent": "modify", "plan": None}) == "extract_brief"
    assert route_after_classify({"intent": "ask", "plan": None}) == "extract_brief"
    assert route_after_classify({"intent": "chitchat", "plan": None}) == "chitchat_reply"
    assert route_after_classify({"intent": "modify", "plan": object()}) == "patch_plan"
    assert route_after_classify({"intent": "new_trip", "plan": object()}) == "extract_brief"


def test_route_entry_empty_brief_goes_to_classifier():
    """2026-10-30 线上实锤：Session 新建时 brief 是空 PlanningBrief() 而非
    None，route_entry 把它当'在等回答'直接进 extract——第一条消息（哪怕是
    '你好'）永远绕过意图分类。空 brief 必须走分类链路。
    2026-11-05：分类前统一经过指代消解层（resolve_reference → classify_intent），
    否则"他有多少年历史了"这类代词句在分类时没有先行词。"""
    assert route_entry({"messages": [HumanMessage(content="你好")],
                        "brief": PlanningBrief(),          # 真实 Session 默认值
                        "stage": "new", "asked_extras": []}) == "resolve_reference"
    assert route_entry({"messages": [], "brief": None,
                        "stage": "new", "asked_extras": []}) == "resolve_reference"


def test_route_entry_slot_filling_still_bypasses():
    """真实进行中的追问不受影响：brief 有内容且缺项 → 直接抽取。"""
    waiting = PlanningBrief(city="拉萨")                    # days 还没答
    assert route_entry({"messages": [HumanMessage(content="三天")],
                        "brief": waiting,
                        "stage": "new", "asked_extras": []}) == "extract_brief"
    soft_waiting = PlanningBrief(city="拉萨", days=3)       # 软性项没答过
    assert route_entry({"messages": [HumanMessage(content="深圳")],
                        "brief": soft_waiting,
                        "stage": "new", "asked_extras": []}) == "extract_brief"
    # 追问状态（stage=clarify）无条件进抽取
    assert route_entry({"messages": [HumanMessage(content="三天")],
                        "brief": PlanningBrief(),
                        "stage": "clarify", "asked_extras": []}) == "extract_brief"
    # 需求齐了（软性项都已答/已问）→ 该走分类链路（先消解指代再分类）
    full = PlanningBrief(city="拉萨", days=3, origin="深圳",
                         intercity="flight", transport="drive")
    assert route_entry({"messages": [HumanMessage(content="你好")],
                        "brief": full,
                        "stage": "new", "asked_extras": []}) == "resolve_reference"


def test_entry_stage_keeps_clarify():
    """API 入口必须保留 clarify，否则 route_entry 的 bypass 是死代码。

    2026-11-16 真机 bug：第三轮"到了打车"被当成寒暄回"路上注意安全"。
    根因是 _entry_stage 恒返回 new——route_entry 第二道判断是
    "缺项且没问过"，问过就放行，可用户还没答，于是短回答落到分类器。
    """
    from app.api.chat import _entry_stage
    from app.store.sessions import Session

    waiting = Session(session_id="t1")
    waiting.brief = PlanningBrief(city="西安", days=3, origin="郑州",
                                  intercity="rail")   # transport 已问、还没答
    waiting.asked_extras = ["party", "budget", "date_start", "origin",
                            "intercity", "transport"]
    waiting.stage = "clarify"
    assert _entry_stage(waiting) == "clarify"

    # 有 plan 之后即使在 clarify 残留值上，也必须走增量修改，不能回抽取
    waiting.plan = object()
    assert _entry_stage(waiting) == "modify"

    # 首轮没有 clarify 标记 → 仍交给分类器（"你好"不该被抽成需求）
    fresh = Session(session_id="t2")
    assert _entry_stage(fresh) == "new"


@pytest.mark.anyio
async def test_chitchat_reply_fallback():
    """寒暄回复 LLM 失败 → 固定文案兜底，会话状态放回可继续规划。"""
    out = await chitchat_reply({"messages": [HumanMessage(content="你好")],
                                "plan": None})
    assert out["messages"][0].content
    assert out["stage"] == "new"


@pytest.mark.anyio
async def test_greeting_reply_is_canonical_without_llm(monkeypatch):
    """打招呼必须给固定开场白：问候 + 自报家门 + 能做什么 + 引导说需求，不调 LLM。"""
    async def boom(system, user):
        raise AssertionError("打招呼不应触发 LLM 调用")

    monkeypatch.setattr(nodes, "chat_json", boom)
    out = await chitchat_reply({"messages": [HumanMessage(content="你好")],
                                "plan": None})
    text = out["messages"][0].content
    assert text.startswith("你好")
    assert "Trip Agent" in text
    assert "行程规划助手" in text
    assert "想去哪座城市" in text
    assert out["stage"] == "new"


@pytest.mark.anyio
async def test_identity_reply_introduces_self_without_llm(monkeypatch):
    """身份提问（你是谁 / 你能干什么）返回固定自我介绍，口径稳定、不调 LLM。"""
    async def boom(system, user):
        raise AssertionError("身份提问不应触发 LLM 调用")

    monkeypatch.setattr(nodes, "chat_json", boom)
    for q in ("你是谁", "你是什么模型，你能干什么", "介绍一下你自己"):
        out = await chitchat_reply({"messages": [HumanMessage(content=q)],
                                    "plan": None})
        text = out["messages"][0].content
        assert "Trip Agent" in text and "能帮你" in text
        assert out["stage"] == "new"


@pytest.mark.anyio
async def test_other_chitchat_uses_llm_reply(monkeypatch):
    """道谢/告别等非模板闲聊走 LLM，并采用其回复。"""
    async def fake_chat_json(system, user):
        return {"reply": "不客气，有出行计划随时告诉我。"}

    monkeypatch.setattr(nodes, "chat_json", fake_chat_json)
    out = await chitchat_reply({"messages": [HumanMessage(content="谢谢")],
                                "plan": None})
    assert out["messages"][0].content == "不客气，有出行计划随时告诉我。"


# ---------- search_ask：查计划外信息并介绍（2026-10-30 用户实测缺口） ----------

def test_search_ask_routes_to_search_reply():
    assert route_after_classify({"intent": "search_ask", "plan": None}) == "search_reply"
    # 有行程也一样——查计划外信息不依赖行程存在
    assert route_after_classify({"intent": "search_ask", "plan": object()}) == "search_reply"


def _mk_poi(name, rating, price=None, hours=None):
    from datetime import datetime as _dt
    from app.models.facts import Poi
    return Poi(poi_id=f"id-{name}", name=name, category="viewpoint",
               raw_typecode="景点", location=(118.1, 24.4), rating=rating,
               price_avg=price, open_hours=hours, address=f"{name}路1号",
               fetched_at=_dt(2026, 10, 30, 9, 0))


@pytest.mark.anyio
async def test_search_reply_happy_path(monkeypatch):
    """查"厦门最热门的景点"→ 高德现查 → LLM 组稿（数字全来自结果）。"""
    async def fake_chat_json(system, user):
        if "搜索查询构造器" in system:
            return {"city": "厦门", "keywords": ["景点"]}
        return {"intro": "鼓浪屿4.8分最热门；菽庄花园4.6分，人均30元。"}

    async def fake_search(city, keywords, **kw):
        assert city == "厦门" and keywords == ["景点"]
        return [_mk_poi("鼓浪屿", 4.8), _mk_poi("菽庄花园", 4.6, price=30)]

    monkeypatch.setattr(nodes, "chat_json", fake_chat_json)
    monkeypatch.setattr(nodes, "search_poi", fake_search)
    out = await search_reply({"messages": [HumanMessage(content="介绍一下厦门最热门的景点")],
                              "brief": PlanningBrief()})
    assert "鼓浪屿" in out["messages"][0].content
    assert out["stage"] == "done"


@pytest.mark.anyio
async def test_search_reply_audit_rejects_hallucinated_numbers(monkeypatch):
    """intro 编了搜索结果里没有的数字 → 审计拒收 → 事实列表兜底。"""
    async def fake_chat_json(system, user):
        if "搜索查询构造器" in system:
            return {"city": "厦门", "keywords": ["景点"]}
        return {"intro": "鼓浪屿门票90元，建于1843年。"}  # 两个数字都是编的

    async def fake_search(city, keywords, **kw):
        return [_mk_poi("鼓浪屿", 4.8)]

    monkeypatch.setattr(nodes, "chat_json", fake_chat_json)
    monkeypatch.setattr(nodes, "search_poi", fake_search)
    out = await search_reply({"messages": [HumanMessage(content="查查厦门景点")],
                              "brief": PlanningBrief()})
    text = out["messages"][0].content
    assert "鼓浪屿" in text and "4.8分" in text   # 事实列表兜底
    assert "1843" not in text and "门票90" not in text


@pytest.mark.anyio
async def test_search_reply_no_city_asks(monkeypatch):
    """城市抽不到、brief 里也没有 → 追问城市，不瞎查。"""
    async def fake_chat_json(system, user):
        if "搜索查询构造器" in system:
            return {"city": None, "keywords": ["景点"]}
        raise AssertionError("不应走到组稿")

    async def fake_search(city, keywords, **kw):
        raise AssertionError("不应调高德")

    monkeypatch.setattr(nodes, "chat_json", fake_chat_json)
    monkeypatch.setattr(nodes, "search_poi", fake_search)
    out = await search_reply({"messages": [HumanMessage(content="最热门的景点有哪些")],
                              "brief": PlanningBrief()})
    assert "哪个城市" in out["messages"][0].content


@pytest.mark.anyio
async def test_search_reply_city_falls_back_to_brief(monkeypatch):
    """消息里没说城市 → 用 brief 里的目的地城市（行程上下文合理延伸）。"""
    async def fake_chat_json(system, user):
        if "搜索查询构造器" in system:
            return {"city": None, "keywords": ["博物馆"]}
        return {"intro": "西藏博物馆4.4分。"}

    async def fake_search(city, keywords, **kw):
        assert city == "拉萨"
        return [_mk_poi("西藏博物馆", 4.4)]

    monkeypatch.setattr(nodes, "chat_json", fake_chat_json)
    monkeypatch.setattr(nodes, "search_poi", fake_search)
    out = await search_reply({"messages": [HumanMessage(content="有什么博物馆")],
                              "brief": PlanningBrief(city="拉萨")})
    assert "西藏博物馆" in out["messages"][0].content


# ---------- 介绍类守卫（2026-10-30 用户实测：行程内地点的详细介绍被分进 ask，
# explain 没有位置/出名/玩法数据 → 降级全程概述模板，答非所问） ----------

@pytest.mark.anyio
async def test_intro_of_plan_poi_forces_search_ask(monkeypatch):
    """详细介绍行程里的地点（位置/出名/攻略）→ 守卫强制 search_ask，
    不信任 LLM 分类（deepseek 实测把它分成 ask）。LLM 若被调用即失败。"""
    async def must_not_call(system, user):
        raise AssertionError("介绍类守卫应在 LLM 之前生效")

    monkeypatch.setattr(nodes, "chat_json", must_not_call)
    text = "给我详细介绍下鼓浪屿，比如位置，以什么出名，到了那里能玩什么，游玩攻略"
    plan = object()
    out = await classify_intent(_state(text, plan=plan))
    assert out["intent"] == "search_ask"
    assert route_after_classify({**out, "plan": plan}) == "search_reply"


@pytest.mark.anyio
async def test_intro_guard_spares_planning_requests(monkeypatch):
    """带天数/预算/人数的是规划需求，不拦 → 走 LLM 分类结果。"""
    async def fake_chat_json(system, user):
        return {"intent": "new_trip"}

    monkeypatch.setattr(nodes, "chat_json", fake_chat_json)
    out = await classify_intent(_state("西安3天带6岁孩子玩什么，预算3000"))
    assert out["intent"] == "new_trip"


@pytest.mark.anyio
async def test_intro_guard_spares_itinerary_structure(monkeypatch):
    """问行程结构本身（概览/第几天/为什么这么排）→ 仍走 ask/explain。"""
    async def fake_chat_json(system, user):
        return {"intent": "ask"}

    monkeypatch.setattr(nodes, "chat_json", fake_chat_json)
    plan = object()
    out = await classify_intent(_state("详细介绍一下这个行程", plan=plan))
    assert out["intent"] == "ask"
    assert route_after_classify({**out, "plan": plan}) == "explain"


@pytest.mark.anyio
async def test_explain_fallback_targets_named_poi(monkeypatch):
    """explain 兜底：问题点名行程里的地名 → 只讲那个点，不给全程概述。"""
    from datetime import datetime as _dt, time as _time
    from app.models.brief import PlanningBrief as PB
    from app.models.facts import Poi as PoiM
    from app.models.plan import Block, DayPlan, TripPlan

    def poi(pid, name, rating):
        return PoiM(poi_id=pid, name=name, category="viewpoint",
                    raw_typecode="景点", location=(118.1, 24.4), rating=rating,
                    price_avg=None, open_hours=None, address=f"{name}路1号",
                    fetched_at=_dt(2026, 10, 30, 9, 0))

    facts = {"gly": poi("gly", "鼓浪屿风景名胜区", 4.7),
             "bwg": poi("bwg", "厦门博物馆", 4.5)}
    day = DayPlan(date=None, weather=None, blocks=[
        Block(start=_time(9, 0), end=_time(11, 0), poi_id="bwg"),
        Block(start=_time(13, 30), end=_time(17, 30), poi_id="gly"),
    ])
    plan = TripPlan(version=1, brief_snapshot=PB(), days=[day])

    async def boom(system, user):
        raise LLMError("down")

    monkeypatch.setattr(nodes, "chat_json", boom)
    state = {"messages": [HumanMessage(content="详细介绍下鼓浪屿，以什么出名")],
             "plan": plan, "candidates": list(facts.values()),
             "brief": PB()}
    out = await nodes.explain(state)
    text = out["messages"][0].content
    assert "鼓浪屿风景名胜区" in text and "第1天" in text
    assert "厦门博物馆" not in text   # 不再全程概述


# ---------- 2026-12-21 截图：空会话指代被反问"查哪个城市" ----------

@pytest.mark.anyio
async def test_empty_session_deictic_poi_asks_name_not_city(monkeypatch):
    """空会话发「这个餐厅有什么招牌菜」没有可指对象：直接澄清并让用户说全名，
    不能回「查哪个城市的？」。"""
    async def must_not_call(system, user):
        raise AssertionError("有指代但无上下文，澄清守卫应在 LLM 之前生效")

    from app.graph.nodes import clarify_reply
    monkeypatch.setattr(nodes, "chat_json", must_not_call)
    st = {"messages": [HumanMessage(content="这个餐厅有什么招牌菜")],
          "brief": PlanningBrief()}
    out = await classify_intent(st)
    assert out["intent"] == "clarify_ref"
    assert route_after_classify({**out, "plan": None}) == "clarify_reply"
    r = await clarify_reply(st)
    text = r["messages"][0].content
    assert "哪一家" in text and "哪个城市" not in text
    assert "全名" in text


@pytest.mark.anyio
async def test_named_restaurant_without_city_prompts_city_and_remembers(monkeypatch):
    """「介绍下鼓楼清真餐厅」没说城市：点名问城市，并把待查对象记进 pending_search。"""
    async def fake_chat_json(system, user):
        assert "搜索查询构造器" in system
        return {"city": None, "keywords": ["鼓楼清真餐厅"]}

    async def must_not_search(*a, **k):
        raise AssertionError("没城市不能查高德")

    monkeypatch.setattr(nodes, "chat_json", fake_chat_json)
    monkeypatch.setattr(nodes, "search_poi", must_not_search)
    out = await search_reply({"messages": [HumanMessage(content="介绍下鼓楼清真餐厅")],
                              "brief": PlanningBrief()})
    text = out["messages"][0].content
    assert "鼓楼清真餐厅" in text and "哪个城市" in text
    assert out["pending_search"]["keywords"] == ["鼓楼清真餐厅"]


@pytest.mark.anyio
async def test_city_answer_continues_pending_search(monkeypatch):
    """上一轮问城市、用户只回「西安」：接着查鼓楼清真餐厅，不泛搜景点。"""
    async def fake_chat_json(system, user):
        if "搜索查询构造器" in system:
            return {"city": None, "keywords": ["景点"]}   # 抽取器没认出城市/新词
        return {"intro": "西安鼓楼清真餐厅评分4.6，人均68元。"}

    async def fake_search(city, keywords, **kw):
        assert city == "西安" and keywords == ["鼓楼清真餐厅"]
        return [_mk_poi("鼓楼清真餐厅", 4.6, price=68)]

    monkeypatch.setattr(nodes, "chat_json", fake_chat_json)
    monkeypatch.setattr(nodes, "search_poi", fake_search)
    st = {"messages": [HumanMessage(content="西安")], "brief": PlanningBrief(),
          "pending_search": {"keywords": ["鼓楼清真餐厅"],
                             "question": "介绍下鼓楼清真餐厅"}}
    out = await search_reply(st)
    assert "鼓楼清真餐厅" in out["messages"][0].content
    assert out.get("pending_search") is None


@pytest.mark.anyio
async def test_city_reply_with_pending_goes_search_ask(monkeypatch):
    """pending_search 时回城市名直接接 search_reply，不再让分类器当新旅行需求。"""
    async def must_not_call(system, user):
        raise AssertionError("pending_search 时回城市不该再调分类 LLM")

    monkeypatch.setattr(nodes, "chat_json", must_not_call)
    out = await classify_intent({"messages": [HumanMessage(content="西安")],
                                 "brief": PlanningBrief(),
                                 "pending_search": {"keywords": ["鼓楼清真餐厅"]}})
    assert out["intent"] == "search_ask"
