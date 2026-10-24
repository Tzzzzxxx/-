# 工具层公共底座：限流 + 重试 + 降级支撑 + 计时 + 调用计数
# 设计文档 §4.3：个人 Key QPS≈3 → 全局 Semaphore(3) + 相邻请求间隔 ≥200ms
# 降级策略在调用方实现（amap.py / weather.py），这里只负责"失败要可重试、要可归因"

import asyncio
import logging
import time as _time
from datetime import date as _date

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

_AMAP_BASE = "https://restapi.amap.com"

# QPS 超限类 infocode：可重试。其余（key 无效、配额用尽等）直接抛，重试无意义
RETRYABLE_INFOCODES = {"10019", "10020", "10021"}

SEM = asyncio.Semaphore(3)          # 全局并发上限
_MIN_INTERVAL = 0.2                 # 相邻请求最小间隔（秒）
_last_call = 0.0
_call_count = 0
_counter_day: _date | None = None
_gate_lock = asyncio.Lock()


class AmapError(RuntimeError):
    """高德调用最终失败（重试耗尽或不可重试错误）。调用方据此走降级。"""


async def _pace() -> None:
    """保证相邻两次请求间隔 ≥200ms（在 Semaphore 内执行，锁并发也锁间隔）。"""
    global _last_call
    async with _gate_lock:
        wait = _MIN_INTERVAL - (_time.monotonic() - _last_call)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_call = _time.monotonic()


def _maybe_print_daily_count() -> None:
    """每天首次运行打印一次调用计数，防止个人 Key 日额度被悄悄用光。"""
    global _call_count, _counter_day
    today = _date.today()
    if _counter_day != today:
        if _counter_day is not None:
            print(f"[amap] 昨日({ _counter_day })累计调用 {_call_count} 次")
        _counter_day = today
        _call_count = 0


async def amap_get(path: str, params: dict, *, retries: int = 2) -> dict:
    """高德 GET 请求统一入口：限流 → 重试 → 校验 status → 返回原始 JSON。

    失败抛 AmapError，绝不返回编造数据——降级决策留给调用方。
    """
    global _call_count
    _maybe_print_daily_count()
    url = f"{_AMAP_BASE}{path}"
    params = {**params, "key": settings.AMAP_KEY}
    last_err = ""

    for attempt in range(retries + 1):
        async with SEM:
            await _pace()
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    t0 = _time.monotonic()
                    resp = await client.get(url, params=params)
                    elapsed_ms = int((_time.monotonic() - t0) * 1000)
            except httpx.HTTPError as e:
                last_err = f"网络错误: {type(e).__name__}"
                logger.warning("[amap] %s 第%d次网络失败: %s", path, attempt + 1, e)
                await asyncio.sleep(0.5 * (attempt + 1))  # 线性退避后重试
                continue

        _call_count += 1
        logger.debug("[amap] %s %dms", path, elapsed_ms)

        try:
            data = resp.json()
        except ValueError:
            last_err = f"非 JSON 响应 HTTP{resp.status_code}"
            continue

        # v3 接口 status="1" 表示成功；v5 同样约定
        if data.get("status") == "1":
            return data

        infocode = data.get("infocode", "")
        last_err = f"{data.get('info', '未知错误')} (infocode={infocode})"
        if infocode in RETRYABLE_INFOCODES and attempt < retries:
            await asyncio.sleep(0.5 * (attempt + 1))
            continue
        break  # 不可重试错误，直接失败

    raise AmapError(f"高德 {path} 调用失败: {last_err}")
