# 事实层：工具返回的数据，只读，任何模块不得改写
# 铁律：rating / price_avg 缺失时必须是 None，禁止用 0 或默认值填充
#      （0 是"看起来像数据的假数据"，比 None 危险得多）

from datetime import date, datetime

from pydantic import BaseModel, field_validator


class Poi(BaseModel):
    poi_id: str                    # 高德返回的 id，稳定主键
    name: str
    category: str                  # 归一化枚举：museum|park|street|temple|viewpoint|restaurant|other
    raw_typecode: str              # 高德原始 typecode，保留可追溯
    type_label: str = ""           # 高德原始 type 串（"住宿服务;宾馆酒店;经济型连锁酒店"）
                                   # 住宿档位只能从它读——高德不给房价，这是唯一的真实线索
    location: tuple[float, float]  # (lng, lat) —— 高德返回是 "lng,lat" 字符串，注意顺序
    rating: float | None = None    # 3.5~5.0；无评分 None，禁止填 0
    price_avg: float | None = None # 人均（元）；景区常为 None。酒店类目下语义是"每间夜每间房"（见 lodging.py）
    price_source: str | None = None  # "user"（手填）/ "estimate"（参考价估算）；None = 无价
                                     # 不参与任何计算，只给前端标注
    open_hours: str | None = None  # 原样字符串，解析失败也不丢
    address: str = ""
    photo_url: str | None = None   # 高德 photos[0].url，已按域名做缩略图优化（见 amap._thumb）
    tel: str | None = None
    indoor: bool | None = None     # True/False/None(未知)
    source: str = "amap.place.text"
    fetched_at: datetime
    ttl_hours: int = 24

    @field_validator("rating", "price_avg", mode="before")
    @classmethod
    def _missing_to_none(cls, v):
        """高德会用空字符串 "" 或 0 表示'没有数据'，统一归一成 None。
        在模型层做这个防御，工具层忘了转也不会漏出假数字。"""
        if v in ("", None):
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return None if f <= 0 else f

    @field_validator("location", mode="before")
    @classmethod
    def _parse_location(cls, v):
        """高德返回 location="116.39,39.91" 字符串 → (lng, lat) 元组。"""
        if isinstance(v, str):
            parts = v.split(",")
            if len(parts) != 2:
                raise ValueError(f"location 格式非法: {v!r}，期望 'lng,lat'")
            return float(parts[0]), float(parts[1])
        return v


class Weather(BaseModel):
    """高德 v3 天气预报的单日 cast。date 超出预报范围（3-4 天）时整体为 None。"""
    date: date
    day_weather: str
    night_weather: str
    day_temp: int
    night_temp: int
    day_wind: str | None = None
    night_wind: str | None = None

    @property
    def is_rainy(self) -> bool:
        """排程器用它做室内外修正；只看白天，白天出行为主。"""
        return "雨" in self.day_weather


class SourceRef(BaseModel):
    """数据来源脚注：每个事实数字都能回答'从哪来的'。"""
    tool: str              # 如 "amap.place.text"
    query: str             # 发起调用时的查询参数摘要
    fetched_at: datetime
