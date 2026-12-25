"""Agents a user builds: instructions, a model, the tools it may use, connectors and its own documents."""
import uuid

from . import config, connectors, db, tools


def rows(uid):
    return db.rows("SELECT * FROM agents WHERE user_id=%s ORDER BY created, id", uid)


def get(uid, gid):
    return db.one("SELECT * FROM agents WHERE id=%s AND user_id=%s", gid, uid)


def _checked(uid, a) -> dict:
    if a["model"] not in config.MODELS or a["level"] not in config.MODELS[a["model"]]["levels"]:
        raise ValueError("unknown model or thinking level")
    if not set(a["tools"]) <= set(tools.GROUPS):
        raise ValueError("unknown tool group")
    if not set(a["connectors"]) <= {r["id"] for r in connectors.rows(uid)}:
        raise ValueError("unknown connector")
    return {**a, "tools": db.dumps(sorted(set(a["tools"]))), "connectors": db.dumps(sorted(set(a["connectors"])))}


def create(uid, a):
    row = {"id": uuid.uuid4().hex, "user_id": uid, **_checked(uid, a)}
    return db.one(f"INSERT INTO agents ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))}) RETURNING *",  # noqa: S608
                  *row.values())


def update(uid, gid, a):
    row = _checked(uid, a)
    return db.one(f"UPDATE agents SET {', '.join(k + '=%s' for k in row)} WHERE id=%s AND user_id=%s RETURNING *",  # noqa: S608
                  *row.values(), gid, uid)
