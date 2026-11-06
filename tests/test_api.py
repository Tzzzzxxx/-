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
        """追问回答「成都3天」→ brief 在会话里累积 → 直接出 plan。"""
        sid = _new_session()
        client.post("/api/chat", json={"session_id": sid, "message": "带娃出去玩"})
        r = client.post("/api/chat", json={
            "session_id": sid, "message": "成都3天，从重庆坐高铁来，到了地铁"})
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

    def test_poi_detail(self):
        sid = self._make_plan()
        trip = client.get(f"/api/trip/{sid}").json()
        pid = next(iter(trip["pois"]))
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
