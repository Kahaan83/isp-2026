from fastapi.testclient import TestClient

from fraudlens.api import main


def test_health_ok(monkeypatch):
    monkeypatch.setattr(main, "check_db", lambda: True)
    monkeypatch.setattr(main, "check_redis", lambda: True)
    response = TestClient(main.app).get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "db": True, "redis": True}


def test_health_reports_down_dependencies(monkeypatch):
    monkeypatch.setattr(main, "check_db", lambda: False)
    monkeypatch.setattr(main, "check_redis", lambda: False)
    response = TestClient(main.app).get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "db": False, "redis": False}


def test_checks_return_false_when_unreachable(monkeypatch):
    from fraudlens.config import get_settings

    monkeypatch.setenv("FRAUDLENS_DATABASE_URL", "postgresql://u:p@127.0.0.1:1/x")
    monkeypatch.setenv("FRAUDLENS_REDIS_URL", "redis://127.0.0.1:1/0")
    get_settings.cache_clear()
    try:
        assert main.check_db() is False
        assert main.check_redis() is False
    finally:
        get_settings.cache_clear()


def test_ping_task_eager():
    from fraudlens.worker.app import app
    from fraudlens.worker.tasks import ping

    app.conf.task_always_eager = True
    try:
        assert ping.delay().get(timeout=5) == "pong"
    finally:
        app.conf.task_always_eager = False
