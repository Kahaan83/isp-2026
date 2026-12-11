"""Celery app. Broker and result backend are Settings.redis_url."""

from __future__ import annotations

from celery import Celery

from fraudlens.config import get_settings

_redis = get_settings().redis_url
app = Celery("fraudlens", broker=_redis, backend=_redis, include=["fraudlens.worker.tasks"])
app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    result_expires=3600,
    beat_schedule={
        # Recovery for runs killed without cleanup (worker restart, OOM, hard time limit).
        "sweep-stale-investigations": {
            "task": "fraudlens.sweep_stale_investigations",
            "schedule": 300.0,
        },
    },
)
