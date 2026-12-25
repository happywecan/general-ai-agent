"""The current time, in one place so that evals can fix it."""
from datetime import datetime


def now() -> datetime:
    return datetime.now().astimezone()
