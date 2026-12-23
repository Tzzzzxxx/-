# 参考价估算测试：城市分级 × 酒店档位查表；估算不是报价，必须显式触发。
from datetime import datetime

from app.models.facts import Poi
from app.services.hotel_estimate import (SOURCE, city_level,
                                         estimate_hotel_price, normalize_city)

CENTER = (108.94, 34.34)
BUDGET = "住宿服务;宾馆酒店;经济型连锁酒店"
COMFORT = "住宿服务;宾馆酒店;三星级宾馆"
LUXURY = "住宿服务;宾馆酒店;五星级宾馆"


def _hotel(type_label: str = "", name: str = "测试酒店") -> Poi:
    return Poi(poi_id="h", name=name, category="other", raw_typecode="100000",
               type_label=type_label, location=CENTER, fetched_at=datetime.now())


def test_city_levels():
    assert city_level("深圳") == "一线"
    assert city_level("北京市") == "一线"
    assert city_level("西安") == "新一线"
    assert city_level("西安市") == "新一线"
    assert city_level("桂林") == "其他"
    assert city_level(None) == "其他"
    assert normalize_city(" 西安市 ") == "西安"


def test_benchmark_prices_after_100_cut():
    """一线基准（较最初提案整体下调 100 元）：经济 200 / 舒适 450 / 高档 900。"""
    assert estimate_hotel_price("北京", _hotel(BUDGET))["price"] == 200
    assert estimate_hotel_price("北京", _hotel(COMFORT))["price"] == 450
    assert estimate_hotel_price("北京", _hotel(LUXURY))["price"] == 900


def test_city_downgrade_and_ranges():
    comfort_xa = estimate_hotel_price("西安", _hotel(COMFORT))
    assert comfort_xa["price"] == 380
    assert comfort_xa["city_level"] == "新一线"
    assert (comfort_xa["low"], comfort_xa["high"]) == (250, 510)
    assert comfort_xa["source"] == SOURCE
    other = estimate_hotel_price("桂林", _hotel(LUXURY))
    assert other["price"] == 630
    assert other["low"] < other["price"] < other["high"]


def test_unknown_tier_falls_back_to_comfort():
    """高德 type 读不出档位时按舒适型估，不按最低档低估。"""
    out = estimate_hotel_price("北京", _hotel(""))
    assert out["tier_key"] == "comfort"
    assert out["price"] == 450
    assert "估算" in out["note"]
