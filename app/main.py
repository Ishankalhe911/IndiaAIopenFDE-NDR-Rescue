from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.agent.llm_gemini import GeminiLlmClient, LlmClient
from app.agent.orchestrator import ConversationOrchestrator
from app.api.chat_routes import router as chat_router
from app.api.eval_routes import router as eval_router
from app.api.health import router as health_router
from app.api.ops_routes import router as ops_router
from app.api.webhooks import router as webhooks_router
from app.db.session import dispose_db, init_db
from app.services.workers import BackgroundWorkers
from app.settings import Settings, get_settings
from app.tms.client import TmsClient
from app.tms.rate_limiter import PerKeyRateLimiter

_NOISY_LOGGERS = ("aiosqlite", "sqlalchemy.engine", "httpx", "httpcore")
_FRONTEND_DIST = Path(__file__).resolve().parents[1] / "frontend" / "dist"


def _configure_logging() -> None:
    """Prevent third-party libraries from emitting raw SQL parameters or HTTP payloads."""
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def create_app(
    *,
    tms_client: TmsClient | None = None,
    llm_client: LlmClient | None = None,
    settings: Settings | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    _configure_logging()

    owns_tms_client = tms_client is None
    resolved_tms = tms_client or TmsClient(
        base_url=cfg.tms_base_url,
        fallback_base_url=cfg.tms_fallback_base_url,
        rate_limiter=PerKeyRateLimiter(max_per_minute=cfg.tms_rate_limit_per_min),
        max_retries=cfg.tms_max_retries,
    )
    resolved_llm: LlmClient = llm_client or GeminiLlmClient(cfg)
    orchestrator = ConversationOrchestrator(
        tms_client=resolved_tms,
        llm_client=resolved_llm,
        settings=cfg,
    )
    workers = BackgroundWorkers(
        settings=cfg,
        tms_client=resolved_tms,
        orchestrator=orchestrator,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        _configure_logging()
        await init_db()
        if cfg.enable_background_workers:
            workers.start()
        try:
            yield
        finally:
            if cfg.enable_background_workers:
                await workers.stop()
            if owns_tms_client:
                await resolved_tms.aclose()
            await dispose_db()

    application = FastAPI(
        title="Dellivery NDR Rescue Agent",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    application.state.settings = cfg
    application.state.tms_client = resolved_tms
    application.state.llm_client = resolved_llm
    application.state.orchestrator = orchestrator
    application.state.workers = workers

    application.include_router(health_router)
    application.include_router(eval_router)
    application.include_router(webhooks_router)
    application.include_router(chat_router)
    application.include_router(ops_router)

    assets_dir = _FRONTEND_DIST / "assets"
    if assets_dir.exists():
        application.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    def _spa_index() -> FileResponse | JSONResponse:
        index_file = _FRONTEND_DIST / "index.html"
        if index_file.exists():
            return FileResponse(index_file)
        return JSONResponse(
            status_code=503,
            content={"detail": "Frontend bundle not built yet. Run npm run build in frontend/."},
        )

    @application.get("/", include_in_schema=False, response_model=None)
    async def spa_root() -> FileResponse | JSONResponse:
        return _spa_index()

    @application.get("/ops", include_in_schema=False, response_model=None)
    @application.get("/ops/{_path:path}", include_in_schema=False, response_model=None)
    async def spa_ops(_path: str = "") -> FileResponse | JSONResponse:
        return _spa_index()

    @application.get("/chat", include_in_schema=False, response_model=None)
    @application.get("/chat/{_path:path}", include_in_schema=False, response_model=None)
    async def spa_chat(_path: str = "") -> FileResponse | JSONResponse:
        return _spa_index()

    return application


app = create_app()
