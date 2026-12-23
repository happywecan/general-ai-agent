"""PostgreSQL storage: a connection pool, plain SQL, and numbered migrations in app/migrations."""
import hashlib
import json
import logging
import uuid
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import config

log = logging.getLogger(__name__)
MIGRATIONS = Path(__file__).parent / "migrations"
_pool: ConnectionPool | None = None


def init():
    global _pool
    _pool = ConnectionPool(config.DATABASE_URL, min_size=1, max_size=10, timeout=10,
                           kwargs={"row_factory": dict_row}, open=True)
    _pool.wait(30)
    migrate()


def close():
    global _pool
    if _pool:
        _pool.close()
        _pool = None


def migrate():
    """Applies new files in order. The lock makes this safe when several instances start together."""
    with _pool.connection() as c:
        c.execute("SELECT pg_advisory_xact_lock(727001)")
        c.execute("CREATE TABLE IF NOT EXISTS schema_migrations"
                  "(name text PRIMARY KEY, checksum text NOT NULL, applied timestamptz NOT NULL DEFAULT now())")
        done = {r["name"]: r["checksum"] for r in c.execute("SELECT name, checksum FROM schema_migrations")}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            sql = path.read_text()
            checksum = hashlib.sha256(sql.encode()).hexdigest()
            if path.name in done:
                if done[path.name] != checksum:
                    raise RuntimeError(f"{path.name} was edited after it was applied; add a new migration instead")
                continue
            c.execute(sql)
            c.execute("INSERT INTO schema_migrations (name, checksum) VALUES (%s, %s)", (path.name, checksum))
            log.info("migration_applied", extra={"migration": path.name})


def connection():
    """One transaction: commits at the end of the with block, rolls back on error."""
    return _pool.connection()


def clean(value):
    """PostgreSQL cannot store NUL characters, and tool output may contain them."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {clean(k): clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v) for v in value]
    return value


def dumps(value) -> str:
    return json.dumps(clean(value), ensure_ascii=False)


def rows(sql, *args) -> list[dict]:
    with connection() as c:
        return c.execute(sql, [clean(a) for a in args]).fetchall()


def one(sql, *args) -> dict | None:
    with connection() as c:
        return c.execute(sql, [clean(a) for a in args]).fetchone()


def run(sql, *args) -> int:
    with connection() as c:
        return c.execute(sql, [clean(a) for a in args]).rowcount


# --- conversations -------------------------------------------------------
def create_conversation(title="新對話", project_id=None):
    return one("INSERT INTO conversations (id, title, project_id) VALUES (%s, %s, %s) RETURNING *",
               uuid.uuid4().hex, title, project_id)


def get_conversation(cid):
    return one("SELECT * FROM conversations WHERE id=%s", cid)


def add_messages(cid, items):
    """items: [(role, content_dict, ui_dict)], written atomically so that a tool call is
    never stored without its result (Gemini rejects such a history)."""
    with connection() as c:
        ids = [c.execute("INSERT INTO messages (conversation_id, role, content, ui) VALUES (%s, %s, %s, %s) RETURNING id",
                         (cid, r, dumps(m), dumps(u))).fetchone()["id"] for r, m, u in items]
        c.execute("UPDATE conversations SET updated=now() WHERE id=%s", (cid,))
    return ids


def get_messages(cid):
    return rows("SELECT * FROM messages WHERE conversation_id=%s AND replaced IS NULL ORDER BY id", cid)


def replace_from(cid, message_id):
    """Hides a user message and everything after it. A summary that covered any of it is rebuilt later."""
    with connection() as c:
        if not c.execute("SELECT 1 FROM messages WHERE conversation_id=%s AND id=%s AND role='user' AND replaced IS NULL",
                         (cid, message_id)).fetchone():
            raise ValueError("message not found")
        c.execute("UPDATE messages SET replaced=now() WHERE conversation_id=%s AND id>=%s AND replaced IS NULL",
                  (cid, message_id))
        c.execute("UPDATE conversations SET summary='', summary_until=0 WHERE id=%s AND summary_until>=%s",
                  (cid, message_id))


# --- settings and projects -----------------------------------------------
def get_setting(key, default=""):
    found = one("SELECT value FROM settings WHERE key=%s", key)
    return found["value"] if found else default


def set_setting(key, value):
    run("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value=excluded.value", key, value)


def get_project(pid):
    return one("SELECT * FROM projects WHERE id=%s", pid)


# --- memories ------------------------------------------------------------
def list_memories():
    return rows("SELECT id, text FROM memories ORDER BY id")


def add_memory(text):
    run("INSERT INTO memories (text) VALUES (%s) ON CONFLICT DO NOTHING", text)
    return one("SELECT id, text FROM memories WHERE text=%s", clean(text))


# --- extensions ----------------------------------------------------------
def list_extensions(status=None):
    if status:
        return rows("SELECT * FROM extensions WHERE status=%s ORDER BY created, id", status)
    return rows("SELECT * FROM extensions ORDER BY created, id")


def get_extension(eid):
    return one("SELECT * FROM extensions WHERE id=%s", eid)


def add_extension(kind, name, description, spec, status="draft"):
    try:
        return one("INSERT INTO extensions (id, kind, name, description, spec, status) "
                   "VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
                   uuid.uuid4().hex, kind, name, description, dumps(spec), status)
    except psycopg.errors.UniqueViolation:
        raise ValueError(f"name '{name}' already exists; pick another name") from None
