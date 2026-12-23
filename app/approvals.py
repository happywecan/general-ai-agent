"""Pauses the agent until a human decides. Pending requests live in memory, so a restart cancels them."""
import asyncio
import uuid

from . import config

pending: dict[str, dict[str, tuple[dict, asyncio.Future]]] = {}


async def ask(ctx, **event) -> dict:
    """Returns {"decision": "once" | "always" | "deny", "content": {...}}."""
    aid, future = uuid.uuid4().hex, asyncio.get_running_loop().create_future()
    event = {"type": "approval", "id": aid, **event}
    pending.setdefault(ctx.cid, {})[aid] = (event, future)
    ctx.emit(event)
    try:
        return await asyncio.wait_for(future, config.APPROVAL_TIMEOUT)
    except TimeoutError:
        return {"decision": "deny"}
    finally:
        pending[ctx.cid].pop(aid, None)
        if not pending[ctx.cid]:
            pending.pop(ctx.cid)
        ctx.emit({"type": "approval_done", "id": aid})


def waiting(cid) -> list[dict]:
    return [event for event, _ in pending.get(cid, {}).values()]


def answer(cid, aid, decision) -> bool:
    entry = pending.get(cid, {}).get(aid)
    if not entry or entry[1].done():
        return False
    if decision["decision"] == "always" and not entry[0].get("can_always"):
        return False
    entry[1].set_result(decision)
    return True
