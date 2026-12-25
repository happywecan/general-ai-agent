"""Runs due scheduled tasks as normal agent turns."""
import asyncio
import logging

from . import config, db, schedules, turns

log = logging.getLogger(__name__)
CHECK_SECONDS = 15
NOTE = "[Scheduled run. The user is not present: do the task without asking questions.]"


def launch(row) -> str:
    """Runs in the schedule's own conversation, so results stay together."""
    cid = row["conversation_id"]
    if not cid:
        cid = db.create_conversation(row["user_id"], row["title"], row["project_id"], row["agent_id"])["id"]
    model = row["model"] if row["model"] in config.MODELS else config.DEFAULT_MODEL
    levels = config.MODELS[model]["levels"]
    turns.start(cid, row["prompt"], model=model, level=row["level"] if row["level"] in levels else levels[0],
                connectors=row["connectors"], note=NOTE)
    db.run("UPDATE schedules SET conversation_id=%s, last_run=now() WHERE id=%s", cid, row["id"])
    log.info("schedule_started", extra={"schedule_id": row["id"], "conversation_id": cid})
    return cid


async def worker():
    while True:
        try:
            while row := schedules.claim():
                try:
                    launch(row)
                except turns.Busy:  # the user is chatting there right now
                    db.run("UPDATE schedules SET next_run=now() + interval '1 minute', enabled=true WHERE id=%s", row["id"])
        except Exception:
            log.exception("schedule_failed")
        await asyncio.sleep(CHECK_SECONDS)
