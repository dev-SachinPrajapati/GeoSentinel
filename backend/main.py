# """
# Disaster Monitor API — FastAPI application entry point.
# """
# import asyncio
# import logging
# import time
# from contextlib import asynccontextmanager
# from typing import Any, Callable

# from fastapi import FastAPI, Request
# from fastapi.middleware.cors import CORSMiddleware
# from fastapi.middleware.gzip import GZipMiddleware
# from slowapi import Limiter, _rate_limit_exceeded_handler
# from slowapi.errors import RateLimitExceeded
# from slowapi.util import get_remote_address

# from core.config import get_settings
# from db.database import init_db

# # Fix 2: Import routers directly so Pylance resolves .router attribute correctly
# from routers.disasters import router as disasters_router 
# from routers.websocket import router as websocket_router

# from schemas.disaster import HealthResponse
# from services.ingestion_service import ingestion_loop
# from websocket.manager import manager

# # ── Logging ───────────────────────────────────────────────────────────────────
# logging.basicConfig(
#     level=logging.INFO,
#     format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
# )
# logger = logging.getLogger(__name__)
# settings = get_settings()

# # ── Rate Limiter ──────────────────────────────────────────────────────────────
# limiter = Limiter(key_func=get_remote_address)


# # ── Lifespan ──────────────────────────────────────────────────────────────────
# @asynccontextmanager
# async def lifespan(app: FastAPI):
#     """Startup + shutdown lifecycle."""
#     logger.info("Starting Disaster Monitor API")

#     await init_db()
#     logger.info("Database initialized")

#     ingestion_task = asyncio.create_task(ingestion_loop())
#     logger.info("Ingestion loop started")

#     yield  # App is running

#     ingestion_task.cancel()
#     try:
#         await ingestion_task
#     except asyncio.CancelledError:
#         pass
#     logger.info("Disaster Monitor API shutdown")


# # ── App ───────────────────────────────────────────────────────────────────────
# app = FastAPI(
#     title=settings.APP_NAME,
#     version=settings.APP_VERSION,
#     docs_url="/docs" if settings.DEBUG else None,
#     redoc_url="/redoc" if settings.DEBUG else None,
#     lifespan=lifespan,
# )

# app.state.limiter = limiter

# # Fix 1: type: ignore silences Pylance's strict signature check.
# # slowapi's handler is fully valid at runtime — this is a known slowapi/Pylance gap.
# app.add_exception_handler(
#     RateLimitExceeded,
#     _rate_limit_exceeded_handler,  # type: ignore[arg-type]
# )

# # ── Middleware ────────────────────────────────────────────────────────────────
# app.add_middleware(GZipMiddleware, minimum_size=1000)
# app.add_middleware(
#     CORSMiddleware,
#     allow_origins=settings.ALLOWED_ORIGINS,
#     allow_credentials=True,
#     allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
#     allow_headers=["*"],
# )


# @app.middleware("http")
# async def add_request_timing(request: Request, call_next: Callable[..., Any]) -> Any:
#     start = time.perf_counter()
#     response = await call_next(request)
#     duration_ms = (time.perf_counter() - start) * 1000
#     response.headers["X-Process-Time-Ms"] = f"{duration_ms:.1f}"
#     return response


# # ── Routers ───────────────────────────────────────────────────────────────────
# app.include_router(disasters_router)
# app.include_router(websocket_router)


# # ── Health ────────────────────────────────────────────────────────────────────
# @app.get("/health", response_model=HealthResponse, tags=["health"])
# async def health() -> HealthResponse:
#     return HealthResponse(
#         status="healthy",
#         version=settings.APP_VERSION,
#         database="connected",
#         active_connections=manager.active_count,
#     )


# @app.get("/", tags=["health"])
# async def root() -> dict[str, str]:
#     return {"name": settings.APP_NAME, "version": settings.APP_VERSION, "docs": "/docs"}

"""Disaster Monitor API — entry point (with auth)."""
import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import Any, Callable

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from core.config import get_settings
from core.limiter import limiter
from db.database import init_db

# Import auth models BEFORE init_db so SQLAlchemy registers their tables
import models.auth  # noqa: F401  ← ensures auth_users / auth_otps are created

from routers.disasters import router as disasters_router
from routers.websocket  import router as websocket_router
from routers.auth       import router as auth_router
from routers.summaries  import router as summaries_router
from routers.subscriptions import router as subscriptions_router
from routers.briefings   import router as briefings_router

from schemas.disaster import HealthResponse
from services.ingestion_service import ingestion_loop
from websocket.manager import manager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger   = logging.getLogger(__name__)
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting Disaster Monitor API")
    await init_db()           # creates disaster_events + auth_users + auth_otps + AI tables
    logger.info("Database initialized")

    # Post-commit AI work queue (summaries + subscription matching). Never blocks ingestion.
    from services.event_tasks import event_task_queue
    from services.briefing_scheduler import briefing_scheduler

    await event_task_queue.start()
    await briefing_scheduler.start()

    task = asyncio.create_task(ingestion_loop())
    logger.info("Ingestion loop started")
    yield
    await briefing_scheduler.stop()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await event_task_queue.stop()
    logger.info("Shutdown complete")


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    docs_url="/docs" if settings.DEBUG else None,
    redoc_url="/redoc" if settings.DEBUG else None,
    lifespan=lifespan,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # type: ignore[arg-type]

app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


@app.middleware("http")
async def timing(request: Request, call_next: Callable[..., Any]) -> Any:
    t = time.perf_counter()
    r = await call_next(request)
    r.headers["X-Process-Time-Ms"] = f"{(time.perf_counter()-t)*1000:.1f}"
    return r


# ── Routers ───────────────────────────────────────────────────────────────────
app.include_router(auth_router)       # /api/v1/auth/*
app.include_router(disasters_router)  # /api/v1/disasters/*
app.include_router(summaries_router)      # /api/v1/alerts/{event_id}/summary
app.include_router(subscriptions_router)  # /api/v1/subscriptions/*
app.include_router(briefings_router)      # /api/v1/briefings/*
app.include_router(websocket_router)  # /ws/disasters


@app.get("/health", response_model=HealthResponse, tags=["health"])
async def health():
    return HealthResponse(
        status="healthy",
        version=settings.APP_VERSION,
        database="connected",
        active_connections=manager.active_count,
    )


@app.get("/", tags=["health"])
async def root():
    return {"name": settings.APP_NAME, "version": settings.APP_VERSION}