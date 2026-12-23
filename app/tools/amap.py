# 高德工具：search_poi / route / geocode
# 映射依据：app/tools/fixtures/ 下的真实响应（v5 place/text + v5 direction/driving + v3 geocode）
# 铁律：所有字段值都来自高德返回，本模块不做任何数值发明

from __future__ import annotations  # 注解惰性求值：签名里的 Poi 在导入期还不存在

import asyncio
import logging
from datetime import datetime

from app.models.plan import TravelLeg
from app.tools.registry import AmapError, amap_get

logger = logging.getLogger(__name__)

# 类目归一化：按高德 type 字符串的关键词映射到 6+1 枚举（顺序敏感，先具体后宽泛）
_CATEGORY_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("restaurant", ("餐厅", "美食", "小吃", "餐饮", "饭店", "火锅", "烧烤")),
    ("museum", ("博物馆", "科技馆", "展览馆", "美术馆", "纪念馆", "美术馆")),
    ("temple", ("寺", "庙", "道观", "清真")),
    ("park", ("公园", "植物园", "动物园", "湿地公园")),
    ("street", ("步行街", "历史街区", "古街", "老街", "巷", "坊")),
    ("viewpoint", ("风景名胜", "名胜古迹", "城墙", "塔", "山", "湖", "遗址", "陵")),
]


def normalize_category(type_str: str) -> str:
    for category, keywords in _CATEGORY_RULES:
        if any(kw in type_str for kw in keywords):
            return category
    return "other"


def _infer_indoor(type_str: str) -> bool | None:
    """indoor 是类目层面的分类判断（不是事实数字），由 type 推导：
    博物馆类 True、公园类 False、其余未知 None。"""
    cat = normalize_category(type_str)
    if cat == "museum":
        return True
    if cat == "park":
        return False
    return None


def _thumb(url: str, width: int = 600) -> str:
    """高德图片 URL 按域名分两类，体积差 35 倍（2026-11-06 实测）：

    - store.is.autonavi.com：不加参数就是 ~23KB，加 ?type=pic 反而涨到 156KB → 原样返回
    - aos-comment.amap.com：原图 ~822KB，但阿里 OSS 支持 resize 参数 → w_400 压到 94KB
      文件名里的 _1500_200_ 不能改（改了 404），只能走 query 参数。
    """
    if "aos-comment.amap.com" in url:
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}x-oss-process=image/resize,w_{width}"
    return url


def _first_photo(raw: dict) -> str | None:
    """取第一张图。photos 结构不稳（有时缺失/有时空数组/元素无 url），
    任何异常都返回 None —— 没图是正常状态，前端用色块兜底。

    坑：高德有一半图是 http:// 协议（实测 8/25），页面一旦上 https 就是混合内容，
    浏览器直接拦掉。CDN 本身支持 https，所以这里统一升级协议。
    """
    photos = raw.get("photos")
    if not isinstance(photos, list) or not photos:
        return None
    first = photos[0]
    if not isinstance(first, dict):
        return None
    url = first.get("url")
    if not isinstance(url, str) or not url.startswith("http"):
        return None
    if url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    return _thumb(url)


def _to_poi(raw: dict) -> "Poi":  # noqa: F821 —— 延迟导入避免循环，见模块底部
    from app.models.facts import Poi

    biz = raw.get("business") or {}
    type_str = raw.get("type", "")
    return Poi(
        poi_id=raw["id"],
        name=raw.get("name", ""),
        category=normalize_category(type_str),
        raw_typecode=raw.get("typecode", ""),
        type_label=type_str,                 # 酒店档位（经济型/三星级…）只能从这里读
        location=raw.get("location", ""),   # 字符串 "lng,lat"，模型层解析成 (lng, lat)
        rating=biz.get("rating"),            # "4.4" → 4.4；缺失/"" → None
        price_avg=biz.get("cost"),           # 人均（元），景区常缺 → None
        open_hours=biz.get("opentime_week") or biz.get("opentime_today"),
        address=raw.get("address") or "",
        photo_url=_first_photo(raw),
        tel=biz.get("tel") or None,
        indoor=_infer_indoor(type_str),
        source="amap.place.text",
        fetched_at=datetime.now(),
    )


async def geocode(address: str) -> tuple[str, tuple[float, float]] | None:
    """地址/city 名 → (adcode, (lng, lat))。天气和 around 搜索都依赖它。"""
    data = await amap_get("/v3/geocode/geo", {"address": address})
    geos = data.get("geocodes") or []
    if not geos:
        return None
    g = geos[0]
    lng, lat = g["location"].split(",")
    return g["adcode"], (float(lng), float(lat))


async def search_poi(
    city: str,
    keywords: list[str],
    *,
    types: str | None = None,
    center: tuple[float, float] | None = None,
    radius: int = 20000,
    limit: int = 60,
) -> list[Poi]:  # noqa: F821
    """POI 搜索。有 center 用 v5 place/around，否则 v5 place/text + region 限定城市。

    坑（设计文档 §12）：v5 不传 show_fields 就没有评分和人均！
    分页拉 3 页，按 poi_id 去重。
    """
    from app.models.facts import Poi

    base: dict = {
        "show_fields": "business,photos,cost,indoor",  # 评分/人均的唯一来源
        "page_size": "25",
    }
    if types:
        base["types"] = types
    if center:
        path = "/v5/place/around"
        base.update({"location": f"{center[0]},{center[1]}", "radius": str(radius)})
    else:
        path = "/v5/place/text"
        base.update({"region": city, "city_limit": "true"})
    if keywords:
        base["keywords"] = "|".join(keywords)  # 高德多关键词分隔符是竖线

    pois: dict[str, Poi] = {}
    for page_num in (1, 2, 3):
        data = await amap_get(path, {**base, "page_num": str(page_num)})
        for raw in data.get("pois", []):
            poi_id = raw.get("id")
            if poi_id and poi_id not in pois:
                pois[poi_id] = _to_poi(raw)
        if len(pois) >= limit or int(data.get("count", "0")) <= page_num * 25:
            break
    return list(pois.values())[:limit]


async def route(
    origin: tuple[float, float],
    dest: tuple[float, float],
    mode: str = "drive",
) -> TravelLeg:
    """两点间路径。坐标必须 (lng, lat) 顺序——高德不是 lat,lng（第二个大坑）。

    路径失败抛 AmapError，调用方降级成 minutes=None 显示"待核实"。
    """
    if mode not in ("walk", "drive"):
        # 公交路径 v5/transit/integrated 结构差异大，M1 先不支持，走降级
        raise AmapError(f"暂不支持的出行方式: {mode}")
    endpoint = "/v5/direction/walking" if mode == "walk" else "/v5/direction/driving"
    data = await amap_get(endpoint, {
        "origin": f"{origin[0]},{origin[1]}",
        "destination": f"{dest[0]},{dest[1]}",
        "show_fields": "cost",
    })
    paths = data.get("route", {}).get("paths") or []
    if not paths:
        raise AmapError("路径服务返回空 paths")
    p = paths[0]
    duration_s = int(p["cost"]["duration"])
    return TravelLeg(
        mode=mode,
        minutes=max(1, -(-duration_s // 60)),  # 秒→分钟，向上取整
        distance_m=int(p.get("distance", "0")) or None,
    )


# ---- CLI 调试入口：python -m app.tools.amap 西安 ----

async def _cli(city: str) -> None:
    pois = await search_poi(city, ["景点", "博物馆"], limit=60)
    print(f"\n=== {city} 前 5 个 Poi（共检索 {len(pois)} 个）===")
    for p in pois[:5]:
        print(f"  {p.poi_id}  {p.name}  [{p.category}]"
              f"  评分={p.rating}  人均={p.price_avg}  室内={p.indoor}"
              f"  {p.location}")
    if len(pois) >= 2:
        a, b = pois[0].location, pois[1].location
        leg = await route(a, b, "drive")
        print(f"\n=== 路径验证 {pois[0].name} → {pois[1].name} ===")
        print(f"  驾车 {leg.minutes} 分钟 / {leg.distance_m} 米")


if __name__ == "__main__":
    import sys

    city = sys.argv[1] if len(sys.argv) > 1 else "西安"
    asyncio.run(_cli(city))
