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
def create_conversation(uid, title="新對話", project_id=None, agent_id=None):
    return one("INSERT INTO conversations (id, user_id, title, project_id, agent_id) VALUES (%s, %s, %s, %s, %s) "
               "RETURNING *", uuid.uuid4().hex, uid, title, project_id, agent_id)


def get_conversation(cid):
    """For code that already knows the conversation is allowed. Endpoints check the owner first."""
    return one("SELECT * FROM conversations WHERE id=%s", cid)


def add_messages(cid, items, final=False):
    """items: [(role, content_dict, ui_dict)], appended below the current leaf. Written atomically so that a tool
    call is never stored without its result (Gemini rejects such a history), and together with the progress of
    the run: final=True ends it."""
    with connection() as c:
        leaf = c.execute("SELECT leaf_id FROM conversations WHERE id=%s FOR UPDATE", (cid,)).fetchone()["leaf_id"]
        ids = []
        for role, content, ui in items:
            leaf = c.execute("INSERT INTO messages (conversation_id, parent_id, role, content, ui) "
                             "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                             (cid, leaf, role, dumps(content), dumps(ui))).fetchone()["id"]
            ids.append(leaf)
        c.execute("UPDATE conversations SET updated=now(), leaf_id=%s WHERE id=%s", (leaf, cid))
        c.execute("DELETE FROM runs WHERE conversation_id=%s" if final else
                  "UPDATE runs SET checkpoint=NULL WHERE conversation_id=%s", (cid,))
    return ids


def get_messages(cid):
    """The visible path, oldest first. A parent always has a smaller id than its children."""
    return rows("""
        WITH RECURSIVE path AS (
          SELECT m.* FROM messages m JOIN conversations c ON m.id = c.leaf_id WHERE c.id = %s
          UNION ALL SELECT m.* FROM messages m JOIN path p ON m.id = p.parent_id)
        SELECT * FROM path ORDER BY id""", cid)


def branches(cid) -> dict[int, list[int]]:
    """{message id: all versions at that point} for every message that has more than one."""
    found = rows("SELECT array_agg(id ORDER BY id) AS ids FROM messages WHERE conversation_id=%s "
                 "GROUP BY parent_id HAVING count(*) > 1", cid)
    return {i: r["ids"] for r in found for i in r["ids"]}


def set_leaf(cid, message_id):
    run("UPDATE conversations SET leaf_id=%s WHERE id=%s", message_id, cid)


def show_branch(cid, message_id) -> bool:
    """Shows the path through this message, down to its newest end."""
    leaf = one("""
        WITH RECURSIVE down AS (
          SELECT id FROM messages WHERE id = %s AND conversation_id = %s
          UNION ALL SELECT (SELECT max(m.id) FROM messages m WHERE m.parent_id = d.id) FROM down d WHERE d.id IS NOT NULL)
        SELECT max(id) AS id FROM down""", message_id, cid)["id"]
    if leaf:
        set_leaf(cid, leaf)
    return leaf is not None


# --- projects ------------------------------------------------------------
def get_project(uid, pid):
    return one("SELECT * FROM projects WHERE id=%s AND user_id=%s", pid, uid)


# --- memories ------------------------------------------------------------
def list_memories(uid):
    return rows("SELECT id, text FROM memories WHERE user_id=%s ORDER BY id", uid)


def add_memory(uid, text):
    run("INSERT INTO memories (user_id, text) VALUES (%s, %s) ON CONFLICT DO NOTHING", uid, text)
    return one("SELECT id, text FROM memories WHERE user_id=%s AND text=%s", uid, text)


# --- extensions ----------------------------------------------------------
def list_extensions(uid, status=None):
    return rows("SELECT * FROM extensions WHERE user_id=%s AND (%s::text IS NULL OR status=%s) ORDER BY created, id",
                uid, status, status)


def add_extension(uid, kind, name, description, spec, status="draft"):
    try:
        return one("INSERT INTO extensions (id, user_id, kind, name, description, spec, status) "
                   "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING *",
                   uuid.uuid4().hex, uid, kind, name, description, dumps(spec), status)
    except psycopg.errors.UniqueViolation:
        raise ValueError(f"name '{name}' already exists; pick another name") from None
