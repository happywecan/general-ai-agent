"""One-time move from the first version's SQLite file. The old file is kept, renamed."""
import logging
import sqlite3
from datetime import UTC, datetime

from . import config, db

log = logging.getLogger(__name__)
TABLES = ("conversations", "messages", "memories", "extensions", "connectors")


def run():
    path = config.DATA_DIR / "agent.db"
    if not path.exists() or db.one("SELECT 1 FROM conversations LIMIT 1"):
        return
    old = sqlite3.connect(path)
    old.row_factory = sqlite3.Row
    counts = {}
    try:
        existing = {r[0] for r in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        with db.connection() as c:  # all or nothing
            for table in TABLES:
                if table not in existing:
                    continue
                found = [dict(r) for r in old.execute(f"SELECT * FROM {table} ORDER BY rowid")]  # noqa: S608
                for row in found:
                    if table != "messages":
                        row["user_id"] = "local"
                    for key in ("created", "updated"):
                        if key in row:
                            row[key] = datetime.fromtimestamp(row[key], UTC)
                    identity = "OVERRIDING SYSTEM VALUE" if isinstance(row["id"], int) else ""
                    c.execute(f"INSERT INTO {table} ({', '.join(row)}) {identity} "  # noqa: S608
                              f"VALUES ({', '.join(['%s'] * len(row))})", list(row.values()))
                if found and isinstance(found[0]["id"], int):
                    c.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "  # noqa: S608
                              f"(SELECT max(id) FROM {table}))")
                counts[table] = len(found)
            c.execute("UPDATE messages m SET parent_id=(SELECT max(p.id) FROM messages p "
                      "WHERE p.conversation_id=m.conversation_id AND p.id < m.id)")
            c.execute("UPDATE conversations c SET leaf_id=(SELECT max(id) FROM messages WHERE conversation_id=c.id)")
    finally:
        old.close()
    path.rename(path.with_name("agent.db.migrated"))
    log.info("sqlite_imported", extra={"counts": counts})
