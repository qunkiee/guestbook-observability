import logging
import sys
import time
from contextlib import asynccontextmanager
from typing import Any

import psycopg
import structlog
from fastapi import FastAPI, Request
from fastapi.responses import Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Histogram,
    generate_latest,
)
from pydantic import BaseModel, Field

from config import settings

logging.basicConfig(
    format="%(message)s",
    stream=sys.stdout,
    level=logging.INFO,
)

structlog.configure(
    processors=[
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.JSONRenderer(),
    ],
    logger_factory=structlog.stdlib.LoggerFactory(),
    cache_logger_on_first_use=True,
)

log = structlog.get_logger()

REQUESTS = Counter(
    "http_requests_total",
    "Total HTTP requests",
    ["method", "endpoint", "status"],
)

LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "endpoint"],
    buckets=(.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10),
)


def connect():
    return psycopg.connect(
        settings.database_url,
        connect_timeout=1,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    with connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id SERIAL PRIMARY KEY,
                author TEXT,
                text TEXT
            )
            """
        )

    log.info(
        "application_started",
        environment=settings.app_env,
    )

    yield

    log.info("application_stopped")


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def observe_requests(request: Request, call_next):
    started = time.perf_counter()
    status = 500

    try:
        response = await call_next(request)
        status = response.status_code
        return response

    except Exception:
        log.exception(
            "request_failed",
            method=request.method,
            path=request.url.path,
        )
        raise

    finally:
        elapsed = time.perf_counter() - started
        path = request.url.path

        endpoint = (
            path
            if path in {
                "/",
                "/health",
                "/ready",
                "/messages",
                "/metrics",
                "/alerts/webhook",
            }
            else "other"
        )

        REQUESTS.labels(
            request.method,
            endpoint,
            str(status),
        ).inc()

        LATENCY.labels(
            request.method,
            endpoint,
        ).observe(elapsed)

        log.info(
            "http_request",
            method=request.method,
            path=endpoint,
            status_code=status,
            duration_ms=round(elapsed * 1000, 2),
        )


class Message(BaseModel):
    author: str
    text: str


class AlertWebhook(BaseModel):
    receiver: str | None = None
    status: str
    alerts: list[dict[str, Any]] = Field(default_factory=list)
    groupLabels: dict[str, Any] = Field(default_factory=dict)
    commonLabels: dict[str, Any] = Field(default_factory=dict)
    commonAnnotations: dict[str, Any] = Field(default_factory=dict)


@app.get("/")
def index():
    return {"message": settings.greeting}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready():
    try:
        with connect() as conn:
            conn.execute("SELECT 1")

        return {
            "status": "ready",
            "database": "ok",
        }

    except psycopg.Error:
        log.warning(
            "readiness_failed",
            dependency="postgres",
        )

        return Response(
            '{"status":"not_ready","database":"unavailable"}',
            status_code=503,
            media_type="application/json",
        )


@app.get("/metrics")
def metrics():
    return Response(
        generate_latest(),
        media_type=CONTENT_TYPE_LATEST,
    )


@app.post("/alerts/webhook")
def receive_alert(payload: AlertWebhook):
    log.warning(
        "alert_received",
        status=payload.status,
        receiver=payload.receiver,
        alerts=payload.alerts,
        common_labels=payload.commonLabels,
        common_annotations=payload.commonAnnotations,
    )

    return {"received": True}


@app.get("/messages")
def list_messages():
    with connect() as conn:
        rows = conn.execute(
            "SELECT author, text FROM messages ORDER BY id DESC"
        ).fetchall()

    return [
        {"author": author, "text": text}
        for author, text in rows
    ]


@app.post("/messages")
def add_message(message: Message):
    with connect() as conn:
        conn.execute(
            "INSERT INTO messages (author, text) VALUES (%s, %s)",
            (message.author, message.text),
        )

    return {"ok": True}