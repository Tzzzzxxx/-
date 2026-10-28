# 偏好记忆（设计文档 §7 / TASKS M2-1）
# 机制：行程生成成功后，把 brief 里的"稳定偏好"打分入库；
#       下次生成前取 TOP-K 回填进 brief——只填用户本次没说的字段。
# 铁律（TASKS 坑提示）：本次明说的需求优先级 > 历史偏好，记忆绝不能覆盖当前指令。
# 存储：SQLite（aiosqlite），表 preference(tag PK, weight, last_hit)。
# 打分模型：weight = weight * DECAY + 1（每次命中旧权重衰减一次再加 1）；
#           召回权重 = weight * 0.5 ** (距今天数 / HALF_LIFE_DAYS)（半衰期遗忘）；
#           MIN_WEIGHT = 1.5 → 单次命中（1.0）不召回，两次命中（1.9）才召回。
#           "稳定偏好"必须是重复出现的，一次兴趣不算数。

from __future__ import annotations

import logging
from datetime import date, datetime

import aiosqlite

from app.config import settings
from app.models.brief import PlanningBrief

logger = logging.getLogger(__name__)

DECAY = 0.9            # 每次命中时旧权重的保留比例
HALF_LIFE_DAYS = 14.0  # 半衰期：14 天不出现，权重减半
MIN_WEIGHT = 1.5       # 召回门槛（≥2 次命中才可能过线）
TOP_K = 5


def tags_from_brief(brief: PlanningBrief) -> list[str]:
    """从 brief 提取"稳定偏好"标签。brief 本身就是 extract_brief 的 LLM 产出，
    这里只做确定性映射，不再调一次 LLM（偏好是判断类信息，规则够用）。"""
    tags: list[str] = []
    for tag in brief.interests:
        tags.append(f"interest:{tag}")
    if brief.pace:
        tags.append(f"pace:{brief.pace}")
    return tags


async def apply_preferences(brief: PlanningBrief, prefs: list[dict]) -> list[str]:
    """把召回的偏好回填进 brief（就地修改）。只填"未提及"字段：
    - interests：追加去重（用户说过的标签绝不动，只补历史偏好）
    - pace：仅当用户本次没说（None）才填
    返回实际生效的标签（进 memory_hits，可解释性用）。"""
    hit: list[str] = []
    for p in prefs:
        tag = p["tag"]
        if tag.startswith("interest:"):
            val = tag.split(":", 1)[1]
            if val not in brief.interests:
                brief.interests.append(val)
                hit.append(tag)
        elif tag.startswith("pace:"):
            if brief.pace is None:
                brief.pace = tag.split(":", 1)[1]
                hit.append(tag)
    return hit


class PreferenceStore:
    """preference 表的读写。每个 db 路径一个实例（get_store 单例管理）。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._inited = False

    async def _ensure(self, db: aiosqlite.Connection) -> None:
        if not self._inited:
            await db.execute(
                "CREATE TABLE IF NOT EXISTS preference ("
                "  tag TEXT PRIMARY KEY,"
                "  weight REAL NOT NULL DEFAULT 0,"
                "  last_hit TEXT NOT NULL)"  # ISO 日期
            )
            await db.commit()
            self._inited = True

    async def record_hits(self, tags: list[str],
                          now: date | None = None) -> None:
        """行程生成成功后调用：命中的标签 weight = weight*DECAY + 1。
        表不存在/写失败由调用方兜底——记忆是增益，不是依赖。"""
        if not tags:
            return
        today = (now or date.today()).isoformat()
        async with aiosqlite.connect(self.db_path) as db:
            await self._ensure(db)
            for tag in set(tags):
                await db.execute(
                    "INSERT INTO preference(tag, weight, last_hit) VALUES(?, 1.0, ?) "
                    "ON CONFLICT(tag) DO UPDATE SET "
                    "weight = weight * ? + 1.0, last_hit = ?",  # 衰减旧权重再加本次命中
                    (tag, today, DECAY, today),
                )
            await db.commit()

    async def top_k(self, k: int = TOP_K,
                    now: datetime | None = None) -> list[dict]:
        """按"衰减后权重"取 TOP-K（只返回过门槛的）。
        upsert 时旧权重已乘 DECAY，这里再按距今时间做半衰期遗忘。"""
        ref = now or datetime.now()
        async with aiosqlite.connect(self.db_path) as db:
            await self._ensure(db)
            cursor = await db.execute("SELECT tag, weight, last_hit FROM preference")
            rows = await cursor.fetchall()
        scored: list[dict] = []
        for tag, weight, last_hit in rows:
            days = max(0.0, (ref.date() - date.fromisoformat(last_hit)).days)
            eff = weight * 0.5 ** (days / HALF_LIFE_DAYS)
            if eff >= MIN_WEIGHT:
                scored.append({"tag": tag, "weight": eff})
        scored.sort(key=lambda p: (-p["weight"], p["tag"]))
        return scored[:k]


_store: PreferenceStore | None = None


def get_store() -> PreferenceStore:
    """进程级单例，路径来自 settings.SQLITE_PATH。"""
    global _store
    if _store is None:
        _store = PreferenceStore(settings.SQLITE_PATH)
        # data/ 目录可能不存在，SQLite 连接前建好
        from pathlib import Path
        Path(settings.SQLITE_PATH).parent.mkdir(parents=True, exist_ok=True)
    return _store
