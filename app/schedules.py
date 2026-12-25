"""Scheduled tasks: a saved prompt that runs by itself. The table is the queue, so runs survive restarts.
A run is claimed before it starts: after a crash it is skipped, never repeated."""
import calendar
import uuid
from datetime import datetime, timedelta

from . import clock, db

REPEAT = ("once", "daily", "weekdays", "weekly", "monthly")
MAX_ENABLED = 20


def _matches(day, first, repeat):
    if repeat == "weekdays":
        return day.weekday() < 5
    if repeat == "weekly":
        return day.weekday() == first.weekday()
    if repeat == "monthly":  # the 31st becomes the last day of a shorter month
        return day.day == min(first.day, calendar.monthrange(day.year, day.month)[1])
    return True


def next_run(first: datetime, repeat: str, after: datetime) -> datetime | None:
    """The first run later than `after`. Works in local wall-clock time, so 08:00 stays 08:00."""
    first, after = (d.astimezone().replace(tzinfo=None) for d in (first, after))
    if repeat == "once":
        return first.astimezone() if first > after else None
    day = max(first.date(), after.date())
    while True:
        run = datetime.combine(day, first.time())
        if run > after and _matches(day, first, repeat):
            return run.astimezone()
        day += timedelta(days=1)


def prepare(uid, title, prompt, first_run, repeat, roll=False) -> dict:
    """roll: a single run whose time of day has passed moves to tomorrow."""
    title, prompt = title.strip()[:100], prompt.strip()
    if not title or not 2 <= len(prompt) <= 5000 or repeat not in REPEAT:
        raise ValueError("title, prompt (2-5000 characters) and a valid repeat are required")
    first, now = datetime.fromisoformat(first_run).astimezone(), clock.now()
    if roll and repeat == "once" and first <= now:
        first += timedelta(days=1)
    upcoming = next_run(first, repeat, max(now, first - timedelta(seconds=1)))
    if not upcoming:
        raise ValueError(f"first_run is in the past; it is now {now:%Y-%m-%d %H:%M}")
    if db.one("SELECT count(*) AS n FROM schedules WHERE enabled AND user_id=%s", uid)["n"] >= MAX_ENABLED:
        raise ValueError(f"at most {MAX_ENABLED} active schedules")
    return {"title": title, "prompt": prompt, "repeat": repeat, "first_run": first, "next_run": upcoming}


def create(uid, ready, model, level, connectors=(), project_id=None, agent_id=None) -> dict:
    row = {**ready, "id": uuid.uuid4().hex, "user_id": uid, "model": model, "level": level, "connectors": db.dumps(list(connectors)),
           "project_id": project_id, "agent_id": agent_id}
    return db.one(f"INSERT INTO schedules ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))}) RETURNING *",  # noqa: S608
                  *row.values())


def rows(uid):
    return db.rows("SELECT * FROM schedules WHERE user_id=%s ORDER BY enabled DESC, next_run, id", uid)


def set_enabled(uid, sid, enabled) -> bool:
    row = db.one("SELECT * FROM schedules WHERE id=%s AND user_id=%s", sid, uid)
    if not row:
        return False
    upcoming = next_run(row["first_run"], row["repeat"], clock.now()) if enabled else row["next_run"]
    if not upcoming:
        raise ValueError("這個單次排程的時間已經過了")
    return db.run("UPDATE schedules SET enabled=%s, next_run=%s WHERE id=%s", enabled, upcoming, sid) > 0


def claim() -> dict | None:
    """Takes one due schedule and moves it to its next time. Safe with several instances."""
    with db.connection() as c:
        row = c.execute("SELECT * FROM schedules WHERE enabled AND next_run <= now() "
                        "ORDER BY next_run LIMIT 1 FOR UPDATE SKIP LOCKED").fetchone()
        if row:
            upcoming = next_run(row["first_run"], row["repeat"], clock.now())
            c.execute("UPDATE schedules SET next_run=%s, enabled=%s WHERE id=%s",
                      (upcoming or row["next_run"], upcoming is not None, row["id"]))
    return row
