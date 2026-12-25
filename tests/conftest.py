import asyncio
import os

import psycopg
import pytest

ADMIN = os.getenv("TEST_DATABASE_URL", "postgresql://postgres:test@127.0.0.1:55432/postgres")
NAME = f"test_{os.getpid()}"  # each test process gets its own database, so they can run in parallel
os.environ["DATABASE_URL"] = ADMIN.rsplit("/", 1)[0] + "/" + NAME
os.environ.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)

from fastapi.testclient import TestClient  # noqa: E402

from app import config, db, main, sandbox  # noqa: E402

OWNED = ("conversations", "memories", "extensions", "connectors", "projects", "documents", "schedules")


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for name in ("GOOGLE_CLIENT_ID", "MICROSOFT_CLIENT_ID", "GITHUB_CLIENT_ID"):
        monkeypatch.setattr(config, name, "")
    monkeypatch.setattr(config, "GOOGLE_DRIVE", False)
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")  # a forgotten fake must fail, not cost money
    monkeypatch.setattr(sandbox, "_slots", asyncio.Semaphore(2))  # a semaphore belongs to one event loop


@pytest.fixture(scope="session")
def database():
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(f"CREATE DATABASE {NAME}")
        yield
        c.execute(f"DROP DATABASE {NAME} WITH (FORCE)")


@pytest.fixture
def data(tmp_path, monkeypatch, database):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FILES_DIR", tmp_path / "files")
    monkeypatch.setattr(config, "SANDBOX_URL", "")
    db.init()
    db.run("TRUNCATE conversations, messages, memories, extensions, connectors, documents, chunks, "
           "runs, approvals, agents, projects, settings, schedules, shares, identities, sessions")
    db.run("DELETE FROM users WHERE id <> 'local'")
    db.run("UPDATE users SET instructions='', name='', email=''")
    for table in OWNED:  # production keeps a default for the previous version; here a forgotten owner must fail
        db.run(f"ALTER TABLE {table} ALTER COLUMN user_id DROP DEFAULT")
    yield
    db.close()


@pytest.fixture
def client(data):
    db.close()  # the app opens its own pool
    with TestClient(main.app, base_url="http://localhost", headers={"X-Agent-UI": "1"}) as c:
        yield c
