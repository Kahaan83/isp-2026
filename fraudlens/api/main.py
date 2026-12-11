"""FastAPI app. Routers arrive in P5; P0 provides /health."""

from __future__ import annotations

import psycopg
import redis
from fastapi import FastAPI

from fraudlens.config import get_settings

app = FastAPI(title="FraudLens API")


def check_db() -> bool:
    try:
        with psycopg.connect(get_settings().database_url, connect_timeout=2) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


def check_redis() -> bool:
    try:
        client = redis.Redis.from_url(
            get_settings().redis_url, socket_connect_timeout=2, socket_timeout=2
        )
        return bool(client.ping())
    except Exception:
        return False


@app.get("/health")
def health() -> dict:
    """Liveness plus dependency reachability. 200 while the API process is up."""
    return {"status": "ok", "db": check_db(), "redis": check_redis()}
