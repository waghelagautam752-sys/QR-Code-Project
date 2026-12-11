"""Pytest fixtures for Envision."""

from pathlib import Path
import sys
import pytest
from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend.app.config import Settings
from backend.app.main import create_app


@pytest.fixture()
def app_client(tmp_path):
    db_file = tmp_path / "envision_test.db"
    settings = Settings(
        database_url=f"sqlite:///{db_file}",
        redis_url="",  # Use in-memory cache/rate-limiter fallback for isolated unit tests
        jwt_secret="test-secret-envision",
        rate_limit_requests=1000,
    )
    app = create_app(settings=settings, seed_on_startup=True, enable_rate_limit=True)
    app.state.limiter.reset()  # isolate rate-limit counters between tests
    with TestClient(app) as client:
        yield client, app
