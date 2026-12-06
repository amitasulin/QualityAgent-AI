"""Main FastAPI application"""
import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.core.config import settings
from app.core.audit import AuditMiddleware
from app.core.bootstrap import bootstrap_if_needed
from app.core.security_headers import SecurityHeadersMiddleware
from app.core.database import close_db, engine, init_db
from app.core.exceptions import register_exception_handlers
from app.api.router import api_router

logger = logging.getLogger("qualityagent")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    if settings.ENVIRONMENT.lower() == "production" and settings.SECRET_KEY.startswith(
        "dev-secret"
    ):
        logger.warning(
            "SECRET_KEY is still the development default. Set a strong SECRET_KEY "
            "before exposing this API publicly."
        )
    logger.info("Allowed CORS origins: %s", settings.allowed_origins)
    # Never block startup on the database. A paused or unreachable Postgres must
    # not stop the process from answering /health: Render would otherwise mark
    # the service unhealthy and restart it in a loop.
    if settings.ENVIRONMENT.lower() in ("development", "local"):
        try:
            await init_db()
        except Exception as exc:  # noqa: BLE001 - a local DB may not be running yet
            logger.warning("Database is not reachable at startup: %s", exc)

    # A fresh (or expired-and-replaced) Render database has no schema. Load it
    # in the background so startup and /health stay instant.
    if settings.BOOTSTRAP_DEMO_DATA:
        app.state.bootstrap_task = asyncio.create_task(bootstrap_if_needed())
    yield
    # Shutdown
    await close_db()


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="AI Quality Operations Platform for Manufacturing",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Audit trail: one row per successful mutating API call. Registered before
# GZip so it can read the uncompressed JSON body (and the created record id).
app.add_middleware(AuditMiddleware)

# Compress JSON responses (list/dashboard payloads) for slower connections.
app.add_middleware(GZipMiddleware, minimum_size=500)

# Baseline security headers on every response (including errors and preflight).
app.add_middleware(SecurityHeadersMiddleware)

# Exception handlers
register_exception_handlers(app)

# Include API router
app.include_router(api_router, prefix=settings.API_PREFIX)


@app.get("/health")
async def health_check():
    """Health check endpoint"""
    return {
        "status": "healthy",
        "app": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "environment": settings.ENVIRONMENT,
    }


@app.get("/health/ready")
async def readiness_check():
    """Liveness stays true even when Postgres is down; readiness tells the truth."""
    try:
        async with asyncio.timeout(4):
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001 - any failure means "not ready"
        return JSONResponse(
            status_code=503,
            content={
                "status": "unavailable",
                "database": "unreachable",
                "message": "מסד הנתונים אינו זמין כרגע. נסה שוב בעוד דקה.",
            },
            headers={"Retry-After": "30"},
        )
    return {"status": "ready", "database": "ok"}


@app.get("/")
async def root():
    """Root endpoint"""
    return {
        "message": f"Welcome to {settings.APP_NAME}",
        "version": settings.APP_VERSION,
        "docs": "/docs",
        "health": "/health",
    }