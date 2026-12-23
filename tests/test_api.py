# M3-1 API 层测试：全离线（monkeypatch 高德/天气工具，LLM 走 mock）
#
# 覆盖：session 创建 / SSE 事件顺序（验收：gather→plan→delta→plan→done）/
# 行程查询（POI 展开）/ 结构化 patch / POI 详情 / 追问分支 / 404

import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests.eval.pool import ANCHOR, POOL, _w

client = TestClient(app)


# ---- 工具替身：gather_facts 的三个外部依赖全部打桩 ----

async def fake_geocode(city):
    return "610100", ANCHOR


async def fake_search_poi(*args, **kwargs):
    return list(POOL)


async def fake_get_weather(adcode, day):
    return None  # 离线：无天气数据，走降级路径


async def fake_route(origin, dest, mode):
    """离线路径替身：排程器/patcher 的 route 都经 app.tools.amap.route，统一打桩。"""
    from app.models.plan import TravelLeg
    return TravelLeg(mode=mode, minutes=10, distance_m=1000)


@pytest.fixture(autouse=True)
def patch_tools(monkeypatch):
    import app.graph.nodes as nodes
    import app.tools.amap as amap
    monkeypatch.setattr(nodes, "geocode", fake_geocode)
    monkeypatch.setattr(nodes, "search_poi", fake_search_poi)
    monkeypatch.setattr(nodes, "get_weather", fake_get_weather)
    monkeypatch.setattr(amap, "route", fake_route)


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    frames = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event, data = None, {}
        for line in block.splitlines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        frames.append((event, data))
    return frames


def _new_session() -> str:
    r = client.post("/api/session")
    assert r.status_code == 200
    return r.json()["session_id"]


class TestSessionAndChat:
    def test_session_created(self):
        sid = _new_session()
        assert sid

    def test_chat_unknown_session_404(self):
        r = client.post("/api/chat", json={"session_id": "nope", "message": "hi"})
        assert r.status_code == 404

    def test_chat_sse_event_order_and_plan(self):
        """验收核心：curl -N 能看到 stage 事件依次到达 gather→plan→delta→plan→done。"""
        sid = _new_session()
        r = client.post("/api/chat", json={
            "session_id": sid,
            "message": "西安3天带6岁孩子，预算3000，别太累，从郑州坐高铁来，到了打车"})
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        frames = _parse_sse(r.text)
        # 流序列：stage 事件展开成它的阶段值（gather/plan/...），其余用事件名
        seq = [d["stage"] if e == "stage" else e for e, d in frames]
        events = seq

        # 顺序断言：gather 在 plan 前，plan 后有 delta，最后一个事件是 done
        assert "gather" in seq and "plan" in seq
        assert seq.index("gather") < seq.index("plan")
        assert "delta" in seq and seq[-1] == "done"

        # plan 事件载荷是完整 TripPlan
        plan_evt = next(d for e, d in frames if e == "plan")
        plan = plan_evt["plan"]
        assert plan["version"] == 1
        assert len(plan["days"]) == 3
        assert plan["days"][0]["blocks"], "Day1 应有 block"

        # 会话状态落库：plan 已挂到 session
        from app.store.sessions import get_session
        assert get_session(sid).plan is not None
        assert get_session(sid).stage == "done"

    def test_chat_clarify_when_missing_city(self):
        """没说城市 → 追问分支：有 delta 提问、无 plan 事件、会话 stage=clarify。"""
        sid = _new_session()
        r = client.post("/api/chat", json={"session_id": sid, "message": "带娃出去玩"})
        frames = _parse_sse(r.text)
        events = [e for e, _ in frames]
        assert "plan" not in events
        assert events[-1] == "done"
        delta = next(d for e, d in frames if e == "delta")
        assert delta["text"].strip()
        from app.store.sessions import get_session
        assert get_session(sid).plan is None
        assert get_session(sid).stage == "clarify"

    def test_multi_turn_brief_accumulates(self):
        """追问回答「成都3天」→ brief 在会话里累积 → 直接出 plan。

        第二轮必须把人数/预算也给到：2026-11-15 起这两项是必问项，
        只说城市天数会继续停在追问（它们决定费用口径）。
        """
        sid = _new_session()
        client.post("/api/chat", json={"session_id": sid, "message": "带娃出去玩"})
        r = client.post("/api/chat", json={
            "session_id": sid,
            "message": "成都3天，预算2000，从重庆坐高铁来，到了地铁"})
        plan_evt = next((d for e, d in _parse_sse(r.text) if e == "plan"), None)
        assert plan_evt is not None
        assert plan_evt["plan"]["brief_snapshot"]["city"] == "成都"


class TestTripEndpoints:
    def test_trip_unknown_session_404(self):
        assert client.get("/api/trip/nope").status_code == 404

    def test_trip_before_plan_404(self):
        sid = _new_session()
        assert client.get(f"/api/trip/{sid}").status_code == 404

    def _make_plan(self) -> str:
        sid = _new_session()
        r = client.post("/api/chat", json={
            "session_id": sid,
            "message": "西安3天带6岁孩子，预算3000，从郑州坐高铁来，到了打车"})
        assert next((e for e, _ in _parse_sse(r.text) if e == "plan"), None)
        return sid

    def test_trip_payload_expanded(self):
        sid = self._make_plan()
        r = client.get(f"/api/trip/{sid}")
        assert r.status_code == 200
        body = r.json()
        assert body["plan"]["version"] == 1
        # POI 展开：plan 里每个 poi_id 都能在 pois 里查到
        pids = {b["poi_id"] for d in body["plan"]["days"] for b in d["blocks"]}
        assert pids and pids <= set(body["pois"])
        poi = next(iter(body["pois"].values()))
        assert {"poi_id", "name", "rating", "location"} <= set(poi)
        assert isinstance(body["labels"], dict)
        # 住宿也展开：前端按 lodging_poi_id 回查名字和价格，漏了就只能显示一串 id
        lids = {d["lodging_poi_id"] for d in body["plan"]["days"]
                if d["lodging_poi_id"]}
        assert lids <= set(body["pois"])

    def test_structured_patch_version_bump(self):
        """按钮式修改：POST patch remove → version+1，行程里少一个点。"""
        sid = self._make_plan()
        before = client.get(f"/api/trip/{sid}").json()
        n_before = sum(len(d["blocks"]) for d in before["plan"]["days"])
        victim = before["plan"]["days"][0]["blocks"][0]["poi_id"]
        victim_name = before["pois"][victim]["name"]

        r = client.post(f"/api/trip/{sid}/patch",
                        json={"op": "remove", "day": 1, "poi_name": victim_name})
        assert r.status_code == 200
        after = r.json()
        assert after["plan"]["version"] == 2
        n_after = sum(len(d["blocks"]) for d in after["plan"]["days"])
        assert n_after == n_before - 1
        # 会话里的 plan 已更新
        from app.store.sessions import get_session
        assert get_session(sid).plan.version == 2

    def test_patch_invalid_target_422(self):
        sid = self._make_plan()
        r = client.post(f"/api/trip/{sid}/patch",
                        json={"op": "remove", "day": 1, "poi_name": "不存在的景点"})
        assert r.status_code == 422

    def test_lodging_price_manual_updates_budget(self):
        """C 兜底：手填某晚房价 → 住宿进总价；清除 → 回到无房价口径。"""
        from datetime import datetime

        from app.models.facts import Poi
        from app.services.lodging import rooms_of
        from app.store.sessions import get_session

        sid = self._make_plan()
        s = get_session(sid)
        plan = s.plan
        assert plan is not None and plan.cost is not None
        # 统一成"除了最后一晚，每晚都住 hotel-x 且无房价"（测试池没有真实酒店）
        nights = len(plan.days) - 1
        for i, d in enumerate(plan.days):
            d.lodging_poi_id = "hotel-x" if i < nights else None
        hotel = Poi(poi_id="hotel-x", name="测试酒店", category="other",
                    raw_typecode="100000", location=(108.94, 34.34),
                    fetched_at=datetime.now())
        s.gather_meta = {**s.gather_meta, "lodgings": {"hotel-x": hotel}}
        base_total = plan.cost.total or 0
        rooms = rooms_of(plan.brief_snapshot.party)
        expect = 350 * nights * rooms

        r = client.post(f"/api/trip/{sid}/lodging-price",
                        json={"day": 1, "price": 350})
        assert r.status_code == 200
        body = r.json()
        cost = body["plan"]["cost"]
        assert body["pois"]["hotel-x"]["price_avg"] == 350
        assert body["pois"]["hotel-x"]["price_source"] == "user"
        assert cost["lodging"] == expect
        assert cost["total"] == round(base_total + expect, 2)
        assert not any(x.startswith("住宿") for x in cost["excluded"])

        # 清除手填 → 住宿回到 None，缺口重新出现在 excluded
        r2 = client.post(f"/api/trip/{sid}/lodging-price",
                         json={"day": 1, "price": None})
        assert r2.status_code == 200
        cost2 = r2.json()["plan"]["cost"]
        assert cost2["lodging"] is None
        assert cost2["total"] == base_total
        assert any(x.startswith("住宿") for x in cost2["excluded"])

    def test_lodging_price_estimate_updates_budget(self):
        """参考价估算：source=estimate → 按城市档位取中位价进总价，标 estimate。"""
        from datetime import datetime

        from app.models.facts import Poi
        from app.services.lodging import rooms_of
        from app.store.sessions import get_session

        sid = self._make_plan()
        s = get_session(sid)
        plan = s.plan
        nights = len(plan.days) - 1
        for i, d in enumerate(plan.days):
            d.lodging_poi_id = "hotel-x" if i < nights else None
        hotel = Poi(poi_id="hotel-x", name="测试酒店", category="other",
                    raw_typecode="100000", location=(108.94, 34.34),
                    fetched_at=datetime.now())
        s.gather_meta = {**s.gather_meta, "lodgings": {"hotel-x": hotel}}
        base_total = plan.cost.total or 0
        rooms = rooms_of(plan.brief_snapshot.party)

        # 西安 = 新一线；无档位 → 舒适型中位价 380
        r = client.post(f"/api/trip/{sid}/lodging-price",
                        json={"day": 1, "source": "estimate"})
        assert r.status_code == 200
        body = r.json()
        cost = body["plan"]["cost"]
        assert body["pois"]["hotel-x"]["price_avg"] == 380
        assert body["pois"]["hotel-x"]["price_source"] == "estimate"
        expect = 380 * nights * rooms
        assert cost["lodging"] == expect
        assert cost["total"] == round(base_total + expect, 2)
        assert not any(x.startswith("住宿") for x in cost["excluded"])

        # 手填覆盖估算
        r2 = client.post(f"/api/trip/{sid}/lodging-price",
                         json={"day": 1, "price": 300})
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["pois"]["hotel-x"]["price_source"] == "user"
        assert b2["plan"]["cost"]["lodging"] == 300 * nights * rooms

        # 清除 → 回到待核实
        r3 = client.post(f"/api/trip/{sid}/lodging-price",
                         json={"day": 1, "price": None})
        assert r3.status_code == 200
        cost3 = r3.json()["plan"]["cost"]
        assert cost3["lodging"] is None
        assert cost3["total"] == base_total

    def test_intercity_price_endpoint_updates_budget(self):
        """和住宿同款口径：用户填报大交通票价 → 计入总价；清除 → 恢复缺口。"""
        sid = self._make_plan()
        base = client.get(f"/api/trip/{sid}").json()["plan"]["cost"]
        assert base["intercity"] is None
        assert any("大交通" in x for x in base["excluded"])
        r = client.post(f"/api/trip/{sid}/intercity-price", json={"price": 1200})
        assert r.status_code == 200
        body = r.json()
        c = body["plan"]["cost"]
        assert c["intercity"] == 1200
        assert c["total"] == round((base["total"] or 0) + 1200, 2)
        assert not any(x.startswith("大交通") for x in c["excluded"])
        assert body["plan"]["brief_snapshot"]["intercity_cost"] == 1200
        # 清除 → 回到"大交通（未报价格）"
        r2 = client.post(f"/api/trip/{sid}/intercity-price", json={"price": None})
        c2 = r2.json()["plan"]["cost"]
        assert c2["intercity"] is None and c2["total"] == base["total"]
        assert "大交通（未报价格）" in c2["excluded"]
        # 非正数拒绝
        assert client.post(f"/api/trip/{sid}/intercity-price",
                           json={"price": -5}).status_code == 422

    def test_chat_reported_intercity_price_goes_into_budget(self):
        """对话里报"高铁票1200"：不重排行程，只更新预算口径并回话。"""
        sid = self._make_plan()
        base = client.get(f"/api/trip/{sid}").json()["plan"]["cost"]["total"]
        r = client.post("/api/chat", json={"session_id": sid, "message": "高铁票1200"})
        frames = _parse_sse(r.text)
        plan_evt = next(d for e, d in frames if e == "plan")
        c = plan_evt["plan"]["cost"]
        assert c["intercity"] == 1200
        assert c["total"] == round((base or 0) + 1200, 2)
        assert plan_evt["plan"]["version"] == 1   # 只改预算口径，不重排
        delta = "".join(d["text"] for e, d in frames if e == "delta")
        assert "1200" in delta

    def test_lodging_price_validation(self):
        from datetime import datetime

        from app.models.facts import Poi
        from app.store.sessions import get_session

        sid = self._make_plan()
        s = get_session(sid)
        # 清掉所有住宿安排 → 第 1 天没有住宿可填 → 422
        for d in s.plan.days:
            d.lodging_poi_id = None
        assert client.post(f"/api/trip/{sid}/lodging-price",
                           json={"day": 1, "price": 300}).status_code == 422

        s.plan.days[0].lodging_poi_id = "hotel-x"
        hotel = Poi(poi_id="hotel-x", name="测试酒店", category="other",
                    raw_typecode="100000", location=(108.94, 34.34),
                    fetched_at=datetime.now())
        s.gather_meta = {**s.gather_meta, "lodgings": {"hotel-x": hotel}}
        # 天数越界 / 非正房价 / 离谱房价
        assert client.post(f"/api/trip/{sid}/lodging-price",
                           json={"day": 9, "price": 300}).status_code == 422
        assert client.post(f"/api/trip/{sid}/lodging-price",
                           json={"day": 1, "price": 0}).status_code == 422
        assert client.post(f"/api/trip/{sid}/lodging-price",
                           json={"day": 1, "price": -1}).status_code == 422
        assert client.post(f"/api/trip/{sid}/lodging-price",
                           json={"day": 1, "price": 999999}).status_code == 422
        # 未知会话 → 404
        assert client.post("/api/trip/nope/lodging-price",
                           json={"day": 1, "price": 300}).status_code == 404

    def test_poi_detail(self):
        sid = self._make_plan()
        trip = client.get(f"/api/trip/{sid}").json()
        # 明确取一个已排入行程的 POI：pois 里现在还有酒店，
        # next(iter(...)) 取到哪个不确定，测试不该靠字典顺序
        pid = trip["plan"]["days"][0]["blocks"][0]["poi_id"]
        r = client.get(f"/api/poi/{pid}")
        assert r.status_code == 200
        assert r.json()["poi_id"] == pid

    def test_poi_unknown_404(self):
        assert client.get("/api/poi/nope").status_code == 404


# ---- M3-2：静态前端由 FastAPI 直接伺服（同源，无跨域）----

def test_index_served():
    r = client.get("/")
    assert r.status_code == 200
    assert "Trip Agent" in r.text
    assert "style.css" in r.text      # 2026-11-06 前端重做：样式拆成独立文件

def test_appjs_served():
    r = client.get("/app.js")
    assert r.status_code == 200
    assert "loadAndRenderTrip" in r.text

def test_stylecss_served():
    """样式拆成独立文件后必须同源可达，否则线上是一片裸 HTML。"""
    r = client.get("/style.css")
    assert r.status_code == 200
    assert "--brand" in r.text
