# 高德 POI 图片：解析、缩略图、异常防御
#
# 背景（2026-11-06）：show_fields 里一直要了 photos，但 _to_poi 从没读过它——
# 25/25 个 POI 都有图却被丢了一年。前端"丑"的一半原因是缺图，不是缺 CSS。

import json
from pathlib import Path

from app.tools.amap import _first_photo, _thumb, _to_poi

FIXTURE = (Path(__file__).resolve().parent.parent
           / "app" / "tools" / "fixtures" / "place_text_xian.json")


def test_thumb_resizes_only_aos_domain():
    """两个 CDN 域名体积差 35 倍（实测 822KB vs 23KB），只给大的加 resize 参数。
    加错域名会把 23KB 的图变成 156KB——所以这里是精确断言不是包含断言。"""
    aos = "https://aos-comment.amap.com/X/comment/A_L0_001_1500_200_1_2.jpg"
    assert _thumb(aos) == aos + "?x-oss-process=image/resize,w_600"

    store = "https://store.is.autonavi.com/showpic/abc?type=pic"
    assert _thumb(store) == store

    assert "w_400" in _thumb(aos, width=400)


def test_first_photo_never_raises():
    """photos 结构不稳定：缺失 / 空数组 / 类型不对 / 元素无 url，一律 None。
    没图是正常状态（前端用分类色块兜底），不能让一条烂数据打挂整个采集。"""
    assert _first_photo({}) is None
    assert _first_photo({"photos": []}) is None
    assert _first_photo({"photos": "oops"}) is None
    assert _first_photo({"photos": [None]}) is None
    assert _first_photo({"photos": [{"title": "无地址"}]}) is None
    assert _first_photo({"photos": [{"url": "ftp://example.com/a.jpg"}]}) is None


def test_fixture_pois_all_carry_photo():
    """用真实响应钉死：高德哪天不返回 photos 了，这条会红，提醒前端会全变灰块。"""
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    pois = [_to_poi(p) for p in raw["pois"]]
    assert pois, "fixture 为空，检查采集脚本"
    missing = [p.name for p in pois if not p.photo_url]
    assert not missing, f"以下 POI 没有解析到图片：{missing[:3]}"
    assert all(p.photo_url.startswith("https://") for p in pois)


def test_photo_url_survives_model_dump():
    """前端拿的是 model_dump(mode='json')，新字段必须能序列化出去。"""
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    d = _to_poi(raw["pois"][0]).model_dump(mode="json")
    assert d["photo_url"] and d["photo_url"].startswith("https://")
