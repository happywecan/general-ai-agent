"""Starts agent turns, for the chat endpoint and for scheduled tasks."""
import asyncio

from . import agent, config, db, files

running: dict[str, asyncio.Task] = {}


class Busy(Exception):
    pass


def _title(text, attachments):
    return (text or attachments[0]).split("\n")[0][:30]


def start(cid, text, attachments=(), *, model, level, connectors=(), research=False, replace=None, note=""):
    """Stores the user message and runs the agent as its own task: closing the tab does not lose the
    answer, only stop() cancels it. Returns (message id, queue of events, ending with None).
    `replace` is the id of a user message: it and everything after it is superseded by this one."""
    spec = config.MODELS.get(model)
    if not spec or level not in spec["levels"]:
        raise ValueError("unknown model or thinking level")
    attachments = [files.safe_name(a) for a in attachments]
    if not text and not attachments:
        raise ValueError("empty message")
    if any(not files.path_of(cid, a).is_file() for a in attachments):
        raise ValueError("attachment not found")
    if cid in running:
        raise Busy
    title, before = db.get_conversation(cid)["title"], db.get_messages(cid)
    if replace is not None:
        db.replace_from(cid, replace)
    first = not before or before[0]["id"] == replace
    if first and title in ("新對話", _title(before[0]["ui"]["blocks"][0]["text"], before[0]["ui"]["files"]) if before else ""):
        db.run("UPDATE conversations SET title=%s WHERE id=%s", _title(text, attachments), cid)
    if research:
        note += "[Deep research is on: call deep_research, then write a structured report with citations.]"
    [message_id] = db.add_messages(cid, [("user", agent.user_message(cid, text, attachments, note),
                                          {"blocks": [{"type": "text", "text": text}], "files": attachments})])
    queue: asyncio.Queue = asyncio.Queue()
    task = asyncio.create_task(agent.run(cid, model, level, list(connectors), queue.put_nowait, research=research))
    running[cid] = task

    def finished(_):
        running.pop(cid, None)
        queue.put_nowait(None)

    task.add_done_callback(finished)
    return message_id, queue


async def stop(cid):
    if task := running.get(cid):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def stop_all():
    for task in list(running.values()):
        task.cancel()
    await asyncio.gather(*running.values(), return_exceptions=True)
