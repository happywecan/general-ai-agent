import pytest
from fastapi.testclient import TestClient

from app import config, db, main


@pytest.fixture(autouse=True)
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FILES_DIR", tmp_path / "files")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "SANDBOX_URL", "")
    db.init()


@pytest.fixture
def client():
    with TestClient(main.app, base_url="http://localhost", headers={"X-Agent-UI": "1"}) as c:
        yield c
