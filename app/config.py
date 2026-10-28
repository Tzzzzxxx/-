# 项目配置：pydantic-settings 统一读取 .env
# 设计要点：
# 1. 全项目只在这里读一次环境变量，其他模块一律 from app.config import settings
# 2. 缺必填项时给出人话报错并退出（SystemExit），不甩 traceback
# 3. LLM_PROVIDER=mock 时不要求 DeepSeek key —— mock 是自测开关，必须能离线跑

import sys
from functools import lru_cache

from pydantic import ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # pydantic-settings 配置：从项目根目录的 .env 读入，环境变量优先级更高
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",  # .env 里多写的变量不报错，向前兼容
    )

    # ---- 高德（唯一事实源）----
    AMAP_KEY: str                      # Web 服务 Key（后端，必填）
    AMAP_JS_KEY: str = ""              # 前端地图 Key，可空
    AMAP_JS_SECURITY: str = ""         # JS 安全密钥，可空

    # ---- LLM ----
    LLM_PROVIDER: str = "mock"         # deepseek | claude | mock
    LLM_MODEL: str = "deepseek-chat"
    DEEPSEEK_API_KEY: str = ""         # mock 模式下可空
    DEEPSEEK_BASE_URL: str = "https://api.deepseek.com"
    ANTHROPIC_API_KEY: str = ""        # 可选，Claude 备用

    # ---- 存储 / 缓存 ----
    SQLITE_PATH: str = "./data/app.db"
    CACHE_TTL_HOURS: int = 24

    # ---- 排序器参数（M2-4：权重可配置，不用改代码就能调）----
    RANK_W_PREF: float = 0.30         # 兴趣命中
    RANK_W_QUALITY: float = 0.25      # 质量（评分）
    RANK_W_PROXIMITY: float = 0.20    # 距锚点近
    RANK_W_NOVELTY: float = 0.15      # 多样性
    RANK_W_BUDGET: float = 0.10       # 预算合适
    RANK_KID_BOOST: float = 0.7       # 带娃时亲子类目加成（M2-4 调优收口值，见 docs/tuning.md）
    RANK_MAX_DISTANCE_KM: float = 30.0

    # ---- 排程参数 ----
    PLAN_MAX_SIGHTS_PER_DAY: int = 3  # 每天景点上限（§5.3.2 "2–3 个"）；想排满点调 4

    # ---- 交通费估算（fare.py；都是"估算"不是事实，前端要标注）----
    TAXI_BASE_FARE: float = 13.0      # 打车起步价（元）
    TAXI_BASE_KM: float = 3.0         # 起步里程
    TAXI_PER_KM: float = 2.4          # 超出部分每公里
    TRANSIT_FARE_EST: float = 4.0     # 地铁/公交单程均价估

    # ---- 日志 ----
    LOG_LEVEL: str = "INFO"


@lru_cache  # 单例：整个进程只构建一次 Settings
def get_settings() -> Settings:
    """获取全局配置单例。缺必填项时打印人话报错并退出，不抛 traceback。"""
    try:
        return Settings()
    except ValidationError as e:
        # 从 pydantic 错误里挑出「缺失」类（其余类型错误单独列）
        missing = [
            err["loc"][0]
            for err in e.errors()
            if err["type"] == "missing"
        ]
        lines = ["[配置错误] .env 缺少必填项，请对照 .env.example 补齐："]
        lines += [f"  - {name}" for name in missing]
        lines.append("没有 .env 文件的话，先复制 .env.example 为 .env 再填值。")
        print("\n".join(lines), file=sys.stderr)
        raise SystemExit(1)  # 退出码 1，标准错误输出，无 traceback


# 模块级单例，其他模块直接 from app.config import settings
settings = get_settings()
