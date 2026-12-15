import pytest
from fastapi.testclient import TestClient

from backend.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    with TestClient(app,client=("127.0.0.1", 50000),base_url="http://127.0.0.1") as session:
        yield session
