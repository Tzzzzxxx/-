# 天气工具：高德 v3 weatherInfo（extensions=all，未来 3-4 天预报）
# 设计文档 §4.1：出发日期超过预报范围 → 返回 None，行程照出，不报错

import logging
from datetime import date

from app.models.facts import Weather
from app.tools.registry import AmapError, amap_get

logger = logging.getLogger(__name__)


async def get_weather(city_adcode: str, target: date) -> Weather | None:
    """查目标日期的天气预报。查不到（超出预报范围/服务失败）返回 None。

    注意：调用方要自己捕获 AmapError 吗？——不用，本函数已把"拿不到天气"
    归一成 None，降级矩阵里的『天气失败 → weather=None』在这里收口。
    """
    try:
        data = await amap_get("/v3/weather/weatherInfo", {
            "city": city_adcode,
            "extensions": "all",
        })
    except AmapError as e:
        logger.warning("[weather] 服务失败，降级为 None: %s", e)
        return None

    forecasts = data.get("forecasts") or []
    casts = forecasts[0].get("casts", []) if forecasts else []
    for c in casts:
        if c.get("date") == target.isoformat():
            try:
                return Weather(
                    date=date.fromisoformat(c["date"]),
                    day_weather=c.get("dayweather", ""),
                    night_weather=c.get("nightweather", ""),
                    day_temp=int(c["daytemp"]),
                    night_temp=int(c["nighttemp"]),
                    day_wind=c.get("daywind"),
                    night_wind=c.get("nightwind"),
                )
            except (KeyError, ValueError) as e:
                # 字段畸形：按降级矩阵当"天气不可用"，不阻塞行程
                logger.warning("[weather] cast 字段解析失败: %s", e)
                return None
    return None  # 超出 3-4 天预报范围，属正常情况
