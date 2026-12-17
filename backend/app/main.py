import logging
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
import os
import sys
import re
import asyncio

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from app.config.settings import settings

logger = logging.getLogger("arena.main")

from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.database.connection import engine, Base
    from app.database import models  # noqa: F401  (register tables)
    from app.orchestrator import runtime

    # create_all only creates missing tables (jobs, job_attempts on existing deployments).
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    except Exception as exc:
        logger.error("Could not ensure database schema: %s", type(exc).__name__)
    await runtime.start()
    try:
        yield
    finally:
        await runtime.stop()


app = FastAPI(
    title="ARENA API",
    description="The Operating System for AI Workers - Distributed Multi-Agent Orchestration & Evaluation",
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS if settings.CORS_ORIGINS else ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    raw_msg = str(exc)
    sanitized_msg = raw_msg
    if settings.GROQ_API_KEY and settings.GROQ_API_KEY in sanitized_msg:
        sanitized_msg = sanitized_msg.replace(settings.GROQ_API_KEY, "[REDACTED_API_KEY]")
    if "@" in sanitized_msg and "://" in sanitized_msg:
        sanitized_msg = re.sub(r'://([^:]+):([^@]+)@', r'://\1:[REDACTED_PASSWORD]@', sanitized_msg)
        
    logger.error(f"Unhandled exception on {request.method} {request.url.path}: {sanitized_msg}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": "An internal server error occurred. Please try again later."}
    )

from app.api.endpoints import router
from app.api.orchestration import router as orchestration_router
app.include_router(router, prefix="/api")
app.include_router(orchestration_router, prefix="/api")

@app.get("/")
async def root():
    return {"message": "Welcome to ARENA API", "version": "2.0.0", "status": "online"}

@app.get("/health")
async def health():
    from app.orchestrator import runtime
    queue = await runtime.get_queue()
    return {"status": "ok", "queue_backend": queue.backend, "queue_ok": await queue.ping()}
