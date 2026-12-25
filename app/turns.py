"""Runs agent turns, for the chat endpoint and for scheduled tasks.

A turn is its own task: closing the tab does not stop it. Its events are kept while it runs, so any number of
pages can join late and still see everything. Its progress is in the table `runs`, so it survives a restart."""
import asyncio
import logging
import uuid

from . import agent, config, db, files

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 3  # a turn that kills the process must not do so forever


class Busy(Exception):
    pass


class Run:
    def __init__(self, id, cid, args, checkpoint=None):
        self.id, self.cid, self.args, self.checkpoint = id, cid, args, checkpoint
        self.events: list[dict] = []
        self.base = 0           # events before this one are already stored as messages
        self.done = False
        self.suspended = False  # the process is stopping: leave everything as it is
        self.task: asyncio.Task | None = None
        self._changed = asyncio.Event()

    def _wake(self):
        self._changed.set()
        self._changed = asyncio.Event()

    def emit(self, event):
        self.events.append(event)
        self._wake()

    def saved(self):
        self.base = len(self.events)

    def save_checkpoint(self, value):
        db.run("UPDATE runs SET checkpoint=%s WHERE id=%s", db.dumps(value), self.id)

    def finish(self):
        self.done = True
        self._wake()

    async def follow(self, after=0):
        """Yields every event from number `after` on, past and future."""
        while True:
            changed = self._changed
            while after < len(self.events):
                yield self.events[after]
                after += 1
            if self.done:
                return
            await changed.wait()


running: dict[str, Run] = {}


def _title(text, attachments):
    return (text or attachments[0]).split("\n")[0][:30]


def start(cid, text="", attachments=(), *, model, level, connectors=(), research=False, replace=None, regenerate=None,
          note=""):
    """replace: id of a user message; the new one becomes another branch beside it.
    regenerate: id of a user message that gets another answer. Returns (id of the user message, Run)."""
    spec = config.MODELS.get(model)
    if not spec or level not in spec["levels"]:
        raise ValueError("unknown model or thinking level")
    attachments = [files.safe_name(a) for a in attachments]
    if regenerate is None and not text and not attachments:
        raise ValueError("empty message")
    if any(not files.path_of(cid, a).is_file() for a in attachments):
        raise ValueError("attachment not found")
    if cid in running:
        raise Busy
    path = db.get_messages(cid)
    if (target := replace or regenerate) is not None:
        before = next((m for m in path if m["id"] == target and m["role"] == "user"), None)
        if not before:
            raise ValueError("message not found")
        db.set_leaf(cid, before["parent_id"] if replace else target)
    if regenerate is None:
        first = path[0] if path else None
        auto = _title(first["ui"]["blocks"][0]["text"], first["ui"]["files"]) if first else "新對話"
        if (not first or first["id"] == replace) and db.get_conversation(cid)["title"] == auto:
            db.run("UPDATE conversations SET title=%s WHERE id=%s", _title(text, attachments), cid)
        if research:
            note += "[Deep research is on: call deep_research, then write a structured report with citations.]"
        [target] = db.add_messages(cid, [("user", agent.user_message(cid, text, attachments, note),
                                          {"blocks": [{"type": "text", "text": text}], "files": attachments})])
    run = Run(uuid.uuid4().hex, cid, {"model": model, "level": level, "connector_ids": list(connectors), "research": research})
    db.run("INSERT INTO runs (id, conversation_id, args) VALUES (%s, %s, %s)", run.id, cid, db.dumps(run.args))
    _launch(run)
    return target, run


def _launch(run):
    running[run.cid] = run
    run.task = asyncio.create_task(agent.run(run.cid, emit=run.emit, run=run, **run.args))

    def finished(_):
        running.pop(run.cid, None)
        if not run.suspended:
            db.run("DELETE FROM runs WHERE id=%s", run.id)
        run.finish()

    run.task.add_done_callback(finished)


def resume_all():
    """At startup: continues the turns that the last process left behind."""
    for row in db.rows("UPDATE runs SET attempts=attempts+1 RETURNING *"):
        if row["attempts"] > MAX_ATTEMPTS:
            log.error("turn_abandoned", extra={"conversation_id": row["conversation_id"]})
            agent.save_partial(row["conversation_id"], [], "（這個回覆多次中斷，已停止。請再試一次。）")
            db.run("DELETE FROM runs WHERE id=%s", row["id"])
            continue
        log.info("turn_resumed", extra={"conversation_id": row["conversation_id"], "attempt": row["attempts"]})
        _launch(Run(row["id"], row["conversation_id"], row["args"], row["checkpoint"]))


async def stop(cid):
    if run := running.get(cid):
        run.task.cancel()
        await asyncio.gather(run.task, return_exceptions=True)


async def suspend_all():
    """At shutdown. Nothing is written: resume_all() picks the turns up again."""
    runs = list(running.values())
    for run in runs:
        run.suspended = True
        run.task.cancel()
    await asyncio.gather(*(r.task for r in runs), return_exceptions=True)
