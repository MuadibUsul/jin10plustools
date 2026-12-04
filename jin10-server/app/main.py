"""PLUS 日报服务端入口：uvicorn app.main:app"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler

from app.ai.jev_client import JevClient
from app.ai.worker import AnalysisWorker
from app.api import assets, auth, board, collab, issues, materials
from app.api import briefs, chat2api, export, feedback, feedback_mcp, live, settings as team_settings
try:
    from app.api import news_skill_os
except ImportError as exc:
    # Release patch images built on the legacy runtime may not carry the
    # optional News Skill OS router; its flag is off in that deployment.
    if 'news_skill_os' not in str(exc):
        raise
    news_skill_os = None
from app.config import get_settings
from app.db.session import get_session_factory
from app.services.maintenance import MaintenanceWorker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("plus")


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if settings.jwt_secret == "dev-only-change-me":
        log.warning("PLUS_JWT_SECRET 正在使用开发默认值，生产环境请务必配置随机强密钥")
    worker: AnalysisWorker | None = None
    if settings.ai_worker_enabled:
        worker = AnalysisWorker(get_session_factory(), JevClient.from_settings() if settings.jev_api_key else None, settings.ai_worker_interval_seconds)
        worker.start()
    else:
        log.info("后台 JEV 分析轮询未开启（PLUS_AI_WORKER_ENABLED=false）")
    maintenance = MaintenanceWorker(get_session_factory(), settings.retention_days)
    maintenance.start()
    yield
    maintenance.stop()
    if worker:
        worker.stop()


app = FastAPI(title="PLUS Research API", version="0.2.0", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=512, compresslevel=5)


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    if request.url.path.rstrip('/') == '/api/settings':
        return JSONResponse(status_code=422, content={'detail': '设置格式不正确，请检查字段长度与格式'})
    return await request_validation_exception_handler(request, exc)


app.include_router(auth.router)
app.include_router(materials.router)
app.include_router(assets.router)
app.include_router(issues.router)
app.include_router(board.router)
app.include_router(collab.router)
app.include_router(briefs.router)
app.include_router(team_settings.router)
app.include_router(live.router)
app.include_router(export.router)
app.include_router(feedback.router)
app.include_router(feedback_mcp.router)
if news_skill_os is not None:
    app.include_router(news_skill_os.router)
@app.middleware('http')
async def api_no_store(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith('/api/'):
        if 'cache-control' not in response.headers:
            response.headers['Cache-Control'] = 'no-store'
            response.headers['Pragma'] = 'no-cache'
    return response


app.include_router(chat2api.router)


@app.get("/api/health", tags=["system"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get('/api/ready',tags=['system'])
def ready():
    from sqlalchemy import text
    try:
        with get_session_factory()() as db:db.execute(text('SELECT 1'))
    except Exception:return JSONResponse(status_code=503,content={'status':'unavailable'})
    return {'status':'ready'}


class _WebFiles(StaticFiles):
    """选稿网页静态文件：每次都向服务端确认是否有新版本（未变化时返回 304，不影响速度），
    避免部署后浏览器继续使用缓存的旧脚本 / 样式"""

    async def get_response(self, path: str, scope):  # type: ignore[no-untyped-def]
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


# Explicit workspace routes precede the legacy static-file mount.
_WEB=Path(__file__).parent/'web'
_SKILL_CATEGORIES=frozenset({'volume','turnover','valuation','liquidity','oil_etf','us_barometer','us_structure','token_cost','gpu_rental','editorial_quality'})


@app.api_route('/', methods=['GET', 'HEAD'], include_in_schema=False)
@app.api_route('/login/', methods=['GET', 'HEAD'], include_in_schema=False)
def workspace_page():
    return FileResponse(_WEB/'portal.html',headers={'Cache-Control':'no-cache'})


@app.api_route('/fresh/', methods=['GET', 'HEAD'], include_in_schema=False)
@app.api_route('/annotations/', methods=['GET', 'HEAD'], include_in_schema=False)
def news_page():
    return FileResponse(_WEB/'news.html',headers={'Cache-Control':'no-cache'})


@app.api_route('/daily/', methods=['GET', 'HEAD'], include_in_schema=False)
def daily_page():
    return FileResponse(_WEB/'index.html',headers={'Cache-Control':'no-cache'})


@app.api_route('/briefs/', methods=['GET', 'HEAD'], include_in_schema=False)
def briefs_page():
    return FileResponse(_WEB/'briefs.html',headers={'Cache-Control':'no-cache'})


# Legacy script, guide and extension-download URLs remain available.
@app.api_route('/settings/', methods=['GET', 'HEAD'], include_in_schema=False)
def settings_page():
    return FileResponse(_WEB/'settings.html',headers={'Cache-Control':'no-cache'})


@app.api_route('/skills/', methods=['GET', 'HEAD'], include_in_schema=False)
def skills_page():
    return FileResponse(_WEB/'skills.html',headers={'Cache-Control':'no-cache'})


@app.api_route('/skills/{category}/', methods=['GET', 'HEAD'], include_in_schema=False)
def skill_detail_page(category:str):
    if category not in _SKILL_CATEGORIES:
        raise HTTPException(404,'Skill 不存在')
    return FileResponse(_WEB/'skill-detail.html',headers={'Cache-Control':'no-cache'})


app.mount("/", _WebFiles(directory=Path(__file__).parent / "web", html=True), name="web")
