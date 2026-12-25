"""Pauses the agent until a human decides. The question is stored, so it is still there after a restart."""
import asyncio
import uuid
from datetime import UTC, datetime, timedelta

from . import config, db

pending: dict[str, dict[str, tuple[dict, asyncio.Future]]] = {}


async def ask(ctx, *, resumable=True, **event) -> dict:
    """Returns {"decision": "once" | "always" | "deny", "content": {...}}.
    resumable=False: the tool is already in the middle of something and cannot be started again."""
    run = getattr(ctx, "run", None)
    aid = uuid.uuid4().hex
    seconds = config.APPROVAL_TIMEOUT if resumable else config.MID_CALL_TIMEOUT
    if run:
        if open_ := waiting_row(run.id, ctx.call_index):  # asked before the restart: same question, same deadline
            aid, seconds = open_["id"], max(1, (open_["expires"] - datetime.now(UTC)).total_seconds())
        else:
            db.run("INSERT INTO approvals (id, run_id, call_index, resumable, expires) VALUES (%s, %s, %s, %s, %s)",
                   aid, run.id, ctx.call_index, resumable, datetime.now(UTC) + timedelta(seconds=seconds))
    future = asyncio.get_running_loop().create_future()
    event = {"type": "approval", "id": aid, **event}
    pending.setdefault(ctx.cid, {})[aid] = (event, future)
    ctx.emit(event)
    try:
        return await asyncio.wait_for(future, seconds)
    except TimeoutError:
        _store(aid, {"decision": "deny"})
        return {"decision": "deny"}
    finally:
        pending[ctx.cid].pop(aid, None)
        if not pending[ctx.cid]:
            pending.pop(ctx.cid)
        ctx.emit({"type": "approval_done", "id": aid})


def waiting_row(run_id, call_index) -> dict | None:
    return db.one("SELECT * FROM approvals WHERE run_id=%s AND call_index=%s AND resumable AND decision IS NULL",
                  run_id, call_index)


def _store(aid, decision):
    db.run("UPDATE approvals SET decision=%s WHERE id=%s", db.dumps(decision), aid)


def waiting(cid) -> list[dict]:
    return [event for event, _ in pending.get(cid, {}).values()]


def answer(cid, aid, decision) -> bool:
    entry = pending.get(cid, {}).get(aid)
    if not entry or entry[1].done():
        return False
    if decision["decision"] == "always" and not entry[0].get("can_always"):
        return False
    _store(aid, decision)  # first: from now on the tool may have started
    entry[1].set_result(decision)
    return True
