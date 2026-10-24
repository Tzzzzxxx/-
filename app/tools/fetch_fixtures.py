# 一次性脚本：真实调用高德三个接口，把原始 JSON 落盘 fixtures/
# 依据设计文档 §12：照真实字段写映射，不许凭文档想象

import json
from pathlib import Path

import httpx

FIXTURES = Path(__file__).parent
KEY = "56785a835769bdb04a5528e42cda9cb5"

JOBS = {
    # v5 POI 搜索：西安 + 博物馆（带 show_fields，这是评分/人均的唯一来源）
    "place_text_xian.json": (
        "https://restapi.amap.com/v5/place/text",
        {
            "key": KEY,
            "keywords": "博物馆",
            "region": "西安",
            "city_limit": "true",
            "show_fields": "business,photos,cost,indoor",
            "page_size": "25",
            "page_num": "1",
        },
    ),
    # v5 驾车路径：钟楼 → 兵马俑（lng,lat 顺序！）
    "route_driving.json": (
        "https://restapi.amap.com/v5/direction/driving",
        {
            "key": KEY,
            "origin": "108.943,34.261",        # 钟楼
            "destination": "109.2785,34.3845",  # 兵马俑
            "show_fields": "cost",
        },
    ),
    # v3 天气预报：西安 adcode 610100，extensions=all 带未来 3-4 天
    "weather_forecast.json": (
        "https://restapi.amap.com/v3/weather/weatherInfo",
        {
            "key": KEY,
            "city": "610100",
            "extensions": "all",
        },
    ),
}

for fname, (url, params) in JOBS.items():
    resp = httpx.get(url, params=params, timeout=20)
    data = resp.json()
    (FIXTURES / fname).write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    status = data.get("status", data.get("infocode", "?"))
    count = len(data.get("pois", data.get("route", {}).get("paths", data.get("forecasts", [{}])[0].get("casts", []) if data.get("forecasts") else [])))
    print(f"{fname}: status={status} count={count}")
