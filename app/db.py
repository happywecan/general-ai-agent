"""SQLite storage. One short-lived connection per call keeps it simple and thread-safe."""
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager

from . import config

# Append-only. To change the schema add a new script; never edit one that has shipped.
MIGRATIONS = ["""
CREATE TABLE IF NOT EXISTS conversations(
  id TEXT PRIMARY KEY, title TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL);
-- content = exact Gemini Content JSON (incl. thought signatures), ui = what the browser renders
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  role TEXT NOT NULL, content TEXT NOT NULL, ui TEXT NOT NULL, created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_messages ON messages(conversation_id, id);
CREATE TABLE IF NOT EXISTS memories(
  id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL UNIQUE, created REAL NOT NULL);
-- kind: skill | plugin.  status: draft (needs human approval) | enabled | disabled
CREATE TABLE IF NOT EXISTS extensions(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL UNIQUE, description TEXT NOT NULL,
  spec TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL);
""", """
-- secret is encrypted; tools = pinned definitions; policies = {tool: allow|ask|block} set by the user
CREATE TABLE connectors(
  id TEXT PRIMARY KEY, catalog TEXT NOT NULL, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
  url TEXT NOT NULL UNIQUE, auth TEXT NOT NULL, access TEXT NOT NULL, secret TEXT NOT NULL,
  tools TEXT NOT NULL, policies TEXT NOT NULL, created REAL NOT NULL);
"""]


@contextmanager
def connect():
    con = sqlite3.connect(config.DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    try:
        with con:
            yield con
    finally:
        con.close()


def init():
    config.FILES_DIR.mkdir(parents=True, exist_ok=True)
    with connect() as c:
        c.execute("PRAGMA journal_mode=WAL")
        version = c.execute("PRAGMA user_version").fetchone()[0]
        for i, script in enumerate(MIGRATIONS[version:], version + 1):
            c.executescript(f"BEGIN; {script} PRAGMA user_version={i}; COMMIT;")


def rows(sql, *args):
    with connect() as c:
        return [dict(r) for r in c.execute(sql, args)]


def one(sql, *args):
    found = rows(sql, *args)
    return found[0] if found else None


def run(sql, *args) -> int:
    with connect() as c:
        return c.execute(sql, args).rowcount


# --- conversations -------------------------------------------------------
def create_conversation(title="新對話"):
    cid, now = uuid.uuid4().hex, time.time()
    run("INSERT INTO conversations VALUES(?,?,?,?)", cid, title, now, now)
    return one("SELECT * FROM conversations WHERE id=?", cid)


def get_conversation(cid):
    return one("SELECT * FROM conversations WHERE id=?", cid)


def add_messages(cid, items):
    """items: [(role, content_dict, ui_dict)], written atomically so that a tool call is
    never stored without its result (Gemini rejects such a history)."""
    now = time.time()
    with connect() as c:
        c.executemany(
            "INSERT INTO messages(conversation_id,role,content,ui,created) VALUES(?,?,?,?,?)",
            [(cid, r, json.dumps(m, ensure_ascii=False), json.dumps(u, ensure_ascii=False), now)
             for r, m, u in items])
        c.execute("UPDATE conversations SET updated=? WHERE id=?", (now, cid))


def get_messages(cid):
    out = rows("SELECT * FROM messages WHERE conversation_id=? ORDER BY id", cid)
    for m in out:
        m["content"], m["ui"] = json.loads(m["content"]), json.loads(m["ui"])
    return out


# --- memories ------------------------------------------------------------
def list_memories():
    return rows("SELECT * FROM memories ORDER BY id")


def add_memory(text):
    run("INSERT OR IGNORE INTO memories(text,created) VALUES(?,?)", text, time.time())
    return one("SELECT * FROM memories WHERE text=?", text)


# --- extensions ----------------------------------------------------------
def _ext(row):
    if row:
        row["spec"] = json.loads(row["spec"])
    return row


def list_extensions(status=None):
    sql = "SELECT * FROM extensions" + (" WHERE status=?" if status else "") + " ORDER BY created"
    return [_ext(r) for r in rows(sql, *([status] if status else []))]


def get_extension(eid):
    return _ext(one("SELECT * FROM extensions WHERE id=?", eid))


def add_extension(kind, name, description, spec, status="draft"):
    eid = uuid.uuid4().hex
    try:
        run("INSERT INTO extensions VALUES(?,?,?,?,?,?,?)", eid, kind, name, description,
            json.dumps(spec, ensure_ascii=False), status, time.time())
    except sqlite3.IntegrityError:
        raise ValueError(f"name '{name}' already exists; pick another name") from None
    return get_extension(eid)
