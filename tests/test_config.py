import re
from pathlib import Path

import pytest

from fraudlens.config import REPO, Settings, get_settings


@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch):
    for var in ("FRAUDLENS_WORK_DIR", "FRAUDLENS_DATA_DIR", "FRAUDLENS_MODELS_DIR"):
        monkeypatch.delenv(var, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_defaults_point_inside_repo():
    settings = Settings(_env_file=None)
    assert settings.work_dir.resolve().is_relative_to(REPO.resolve())
    assert settings.data_dir == REPO / "data"
    assert settings.models_dir == REPO / "models"
    assert settings.embed_cache_dir == REPO / "work" / "fastembed"
    assert settings.toolserver_url == "http://toolserver:8100/mcp"
    assert settings.embedder == "fastembed"


def test_get_settings_is_cached():
    assert get_settings() is get_settings()


def test_env_override(monkeypatch):
    monkeypatch.setenv("FRAUDLENS_WORK_DIR", "/tmp/x")
    assert get_settings().work_dir == Path("/tmp/x")


def test_no_hardcoded_drive_paths():
    pattern = re.compile(r"""["'][A-Z]:[/\\]""")
    offenders = [
        f"{path.name}:{lineno}"
        for path in sorted((REPO / "ml" / "training").glob("*.py"))
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line)
    ]
    assert offenders == []
