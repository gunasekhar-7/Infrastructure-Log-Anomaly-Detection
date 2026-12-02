"""FastAPI Main Application Entrypoint for LogPulse AnomalyGuard."""

from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import text

from config.logging import get_logger
from config.settings import settings
from src.api.middleware import (
    CorrelationAndTimingMiddleware,
    RateLimitingMiddleware,
    SecurityHeadersMiddleware,
)
from src.api.routes import (
    alerts_router,
    anomalies_router,
    incidents_router,
    ingest_router,
    logs_router,
    models_router,
    templates_router,
)
from src.api.schemas import HealthResponse, ModelReadinessResponse
from src.database.connection import close_db, get_engine, init_db
from src.exceptions import LogPulseError
from src.models.base import BaseAnomalyDetector

logger = get_logger("api_main")


def setup_otel() -> None:
    """Configure OpenTelemetry tracing.

    Gracefully degrades if OpenTelemetry is not configured.
    In production, set OTEL_ENABLED=true and OTEL_ENDPOINT in .env.
    """
    if settings.APP_ENV != "production":
        logger.info("OpenTelemetry disabled in %s environment", settings.APP_ENV)
        return

    if not getattr(settings, "OTELENABLED", True) is False:
        logger.info("OpenTelemetry enabled - configure OTEL_ENDPOINT in .env for distributed tracing")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager ensuring database lifecycle handling."""
    logger.info("Starting up %s v%s...", settings.APP_NAME, settings.APP_VERSION)
    setup_otel()
    await init_db()
    yield
    logger.info("Shutting down %s...", settings.APP_NAME)
    await close_db()


app = FastAPI(
    title=settings.APP_NAME,
    description="Intelligent Log Anomaly Detection & Incident Monitoring Platform",
    version=settings.APP_VERSION,
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

# 1. CORS Middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 2. Security Headers Middleware
app.add_middleware(SecurityHeadersMiddleware)

# 3. Rate Limiting Middleware
app.add_middleware(RateLimitingMiddleware)

# 4. Observability & Timing Middleware
app.add_middleware(CorrelationAndTimingMiddleware)


# Global Exception Handlers
@app.exception_handler(LogPulseError)
async def handle_domain_error(request, exc: LogPulseError):
    logger.error("Domain exception on %s: %s", request.url.path, exc)
    return JSONResponse(
        status_code=400,
        content={"error": exc.__class__.__name__, "detail": str(exc)},
    )

# 3. Mount Routers under API_PREFIX (/api/v1)
api_prefix = settings.API_PREFIX
app.include_router(ingest_router, prefix=api_prefix)
app.include_router(logs_router, prefix=api_prefix)
app.include_router(templates_router, prefix=api_prefix)
app.include_router(anomalies_router, prefix=api_prefix)
app.include_router(alerts_router, prefix=api_prefix)
app.include_router(incidents_router, prefix=api_prefix)
app.include_router(models_router, prefix=api_prefix)


# 4. Observability Endpoints
@app.get("/healthz", response_model=HealthResponse, tags=["Observability"])
async def health_check() -> HealthResponse:
    """Service health, readiness, and database probe."""
    db_status = "HEALTHY"
    try:
        engine = get_engine()
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        logger.error("Health check failed database ping: %s", exc)
        db_status = f"UNHEALTHY: {exc}"

    return HealthResponse(
        status="UP" if "HEALTHY" in db_status else "DEGRADED",
        version=settings.APP_VERSION,
        database=db_status,
        timestamp=datetime.now(timezone.utc),
    )


@app.get("/metrics", tags=["Observability"])
def prometheus_metrics() -> Response:
    """Prometheus telemetry scrape endpoint."""
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/livez", tags=["Observability"])
def liveness_probe() -> dict:
    """Liveness probe - API is running."""
    return {"status": "alive"}


@app.get("/readyz", tags=["Observability"])
async def readiness_probe() -> dict:
    """Readiness probe - API is healthy and ready."""
    db_status = "HEALTHY"
    try:
        engine = get_engine()
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        logger.error("Readiness check failed: %s", exc)
        db_status = f"UNHEALTHY: {exc}"
    return {"status": "ready" if db_status == "HEALTHY" else "degraded"}


@app.get("/models/health", response_model=list[ModelReadinessResponse], tags=["Models"])
async def model_health_check() -> list[ModelReadinessResponse]:
    """Check health and readiness of all registered anomaly detection models."""
    import os
    from src.api.schemas import ModelReadinessResponse

    model_health: list[ModelReadinessResponse] = []
    model_paths = {
        "Statistical": "./models/checkpoints/statistical_model.json",
        "Isolation Forest": "./models/checkpoints/isolation_forest_model.json",
        "DeepLog LSTM": "./models/checkpoints/deeplog_lstm_model.pt",
        "LSTM Autoencoder": "./models/checkpoints/lstm_autoencoder_model.pt",
        "Hybrid Ensemble": "./models/checkpoints/",
    }

    for model_name, model_path in model_paths.items():
        is_fitted = os.path.exists(model_path) if model_path.endswith(".json") else (
            os.path.exists(model_path) if model_path else False
        )
        # For ensemble, check if both constituent models exist
        if model_name == "Hybrid Ensemble":
            tab_exists = os.path.exists("./models/checkpoints/isolation_forest_model.json")
            seq_exists = os.path.exists("./models/checkpoints/deeplog_lstm_model.pt")
            is_fitted = tab_exists and seq_exists

        model_health.append(ModelReadinessResponse(
            model_name=model_name,
            algorithm=model_name,
            is_fitted=is_fitted,
            threshold=0.5,
        ))

    return model_health


@app.get("/", tags=["Root"])
def root_info() -> dict:
    """Root platform metadata and navigational links."""
    return {
        "platform": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "documentation": "/docs",
        "health": "/healthz",
        "metrics": "/metrics",
        "api_v1": {
            "ingest": f"{api_prefix}/ingest",
            "logs": f"{api_prefix}/logs",
            "templates": f"{api_prefix}/templates",
            "anomalies": f"{api_prefix}/anomalies",
            "alerts": f"{api_prefix}/alerts",
            "incidents": f"{api_prefix}/incidents",
            "models": f"{api_prefix}/models",
        },
    }

