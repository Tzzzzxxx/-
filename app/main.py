# FastAPI 入口。M1-1 阶段只有 /health，路由后续按里程碑挂载。
# 日志在这里初始化一次，全项目用 logging.getLogger(__name__) 拿同名 logger。

import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.config import settings

# ---- 日志初始化：全项目唯一的 basicConfig，别处不许再调 ----
logging.basicConfig(
    level=settings.LOG_LEVEL,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

app = FastAPI(title="travel-agent", version="0.1.0")

# M3-1：聊天（SSE）与行程端点
from app.api.chat import router as chat_router  # noqa: E402
from app.api.trip import router as trip_router  # noqa: E402

app.include_router(chat_router)
app.include_router(trip_router)


@app.get("/health")
def health() -> dict:
    # 存活探针：不依赖任何外部服务，只要进程活着就返回 ok
    return {"ok": True}


# M3-2：前端单页。必须注册在所有 API 路由之后——mount("/") 会兜住
# 它前面没匹配上的一切路径（包括 /health，M3-3 验收时实测踩过），
# html=True 使 / 直接返回 index.html。
app.mount("/", StaticFiles(
    directory=Path(__file__).resolve().parent.parent / "web", html=True,
), name="web")
