"""Celery tasks. P0: ping. Later: score_batch, investigate_alert, tick_holds, run_eval."""

from __future__ import annotations

from fraudlens.worker.app import app


@app.task(name="fraudlens.ping")
def ping() -> str:
    return "pong"
