"""FastAPI application. Run with: `uvicorn app.main:app --reload` (from backend/)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app import __version__
from app.api.routes_jobs import router as jobs_router
from app.api.routes_reference import router as reference_router
from app.core.config import settings
from app.core.database import AsyncSessionLocal, engine
from app.services.llm_extractor import describe_mode

logger = logging.getLogger("veritas.api")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    Path(settings.UPLOAD_DIR).resolve().mkdir(parents=True, exist_ok=True)
    app.state.arq_pool = await create_pool(RedisSettings.from_dsn(settings.REDIS_URL))
    logger.info("Veritas Bill API ready (extraction mode: %s)", describe_mode())
    try:
        yield
    finally:
        await app.state.arq_pool.aclose()
        await engine.dispose()


app = FastAPI(
    title="Veritas Bill API",
    version=__version__,
    description="Deterministic forensic auditing of itemized hospital, pharmacy and repair bills.",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)
app.include_router(jobs_router)
app.include_router(reference_router)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """422 with `{loc, msg, type}` per problem: no echoed input, no validator URLs."""
    issues = [
        {"loc": list(err.get("loc", ())), "msg": str(err.get("msg", "invalid")),
         "type": str(err.get("type", "value_error"))}
        for err in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(issues)})


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Any unexpected error: log the traceback, answer with a plain JSON 500."""
    logger.exception("unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "An unexpected server error occurred. Please try again."},
    )


@app.get("/api/v1/health", tags=["health"])
async def health(request: Request) -> dict[str, Any]:
    database = redis = False
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(text("SELECT 1"))
        database = True
    except (SQLAlchemyError, OSError) as exc:
        logger.warning("health: database check failed: %s", exc)
    pool = getattr(request.app.state, "arq_pool", None)
    if pool is not None:
        try:
            redis = bool(await pool.ping())
        except (RedisError, OSError) as exc:
            logger.warning("health: redis check failed: %s", exc)
    return {
        "status": "ok" if database and redis else "degraded",
        "version": __version__,
        "database": database,
        "redis": redis,
        "extraction_mode": describe_mode(),
    }
