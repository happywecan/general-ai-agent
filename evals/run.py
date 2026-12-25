"""Runs the cases against the real model and compares with the last accepted result.

    docker compose -f compose.test.yaml up -d --wait
    uv run python -m evals.run                         # every case 3 times
    uv run python -m evals.run --model gemini-3.8-flash --case market_not_open_yet
    uv run python -m evals.run --save                  # accept this result as the new baseline

The model, the prompts, the tools and the knowledge base are real. Time, search results and web pages are fixed, so
that a changed score comes from a change in the agent and not in the world."""
import argparse
import asyncio
import json
import os
import sys
import uuid
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path

import psycopg

ADMIN = os.getenv("TEST_DATABASE_URL", "postgresql://postgres:test@127.0.0.1:55432/postgres")
NAME = f"evals_{os.getpid()}"
os.environ["DATABASE_URL"] = ADMIN.rsplit("/", 1)[0] + "/" + NAME

from app import agent, approvals, clock, config, db, files, knowledge, web  # noqa: E402

from .cases import CASES  # noqa: E402

HERE = Path(__file__).parent
BASELINE = HERE / "baseline.json"
CASE_SECONDS = 90
current: ContextVar[dict] = ContextVar("case")
real_now = clock.now


def frozen_now():
    fixed = current.get({}).get("now")
    return datetime.fromisoformat(fixed).astimezone() if fixed else real_now()


async def fake_search(ctx, query):
    found = current.get({}).get("search", "no search results are defined for this case")
    if isinstance(found, str):
        raise ValueError(found)
    sources, summary = [], []
    for title, url, text in found:
        ctx.web_refs += 1
        sources.append({"ref": f"W{ctx.web_refs}", "title": title, "url": url})
        summary.append(f"{text} [W{ctx.web_refs}]")
    return {"summary": "\n".join(summary), "sources": sources}, [query]


async def fake_fetch(url):
    pages = current.get({}).get("pages", {})
    if url not in pages:
        raise ValueError("could not open the page")
    return url, url, pages[url]


async def fake_ask(ctx, **event):
    return {"decision": current.get({}).get("approve", "deny")}


async def fake_extract(data, suffix):
    return [(None, data.decode())]


async def play(case, model, level) -> dict:
    """One conversation of a new user, so that nothing leaks between cases."""
    current.set(case)
    uid = uuid.uuid4().hex
    db.run("INSERT INTO users (id) VALUES (%s)", uid)
    for name, text in case.get("docs", {}).items():
        await knowledge.ingest(knowledge.add(uid, name, text.encode()))
    cid = db.create_conversation(uid)["id"]
    for name, text in case.get("files", {}).items():
        files.save(cid, name, text.encode())
    cost = 0.0
    for say in case["say"]:
        db.add_messages(cid, [("user", agent.user_message(cid, say, list(case.get("files", {}))),
                               {"blocks": [{"type": "text", "text": say}], "files": []})])
        events = []
        await agent.run(cid, model, level, [], events.append)
        cost += sum(e["cost"] for e in events if e["type"] == "usage")
        if errors := [e["message"] for e in events if e["type"] == "error"]:
            raise RuntimeError(errors[0])
    ends = [e for e in events if e["type"] == "tool_end"]
    return {"question": case["say"][-1], "answer": "".join(e["text"] for e in events if e["type"] == "text"),
            "calls": [{"name": e["name"], "args": e["args"], "result": e["result"]} for e in ends],
            "refs": {s["ref"] for e in ends for s in e.get("sources") or []}, "cost": cost}


async def attempt(name, model, level, slots) -> dict:
    async with slots:
        try:
            async with asyncio.timeout(CASE_SECONDS):
                result = await play(CASES[name], model, level)
                failed = [why for ok, why in [await c(result) for c in CASES[name]["checks"]] if not ok]
        except Exception as e:  # an outage is not a wrong answer, and is reported separately
            return {"case": name, "error": f"{type(e).__name__}: {str(e)[:200]}", "cost": 0.0}
        return {"case": name, "failed": failed, "answer": result["answer"], "calls": result["calls"], "cost": result["cost"]}


async def run(args) -> int:
    names = args.case or list(CASES)
    slots = asyncio.Semaphore(args.parallel)
    done = await asyncio.gather(*(attempt(n, args.model, args.level, slots) for n in names for _ in range(args.repeat)))
    baseline = json.loads(BASELINE.read_text()) if BASELINE.exists() else {}
    before = baseline.get(args.model, {})
    scores, worse, errors = {}, [], [r for r in done if "error" in r]
    for n in names:
        runs = [r for r in done if r["case"] == n and "error" not in r]
        if not runs:
            print(f"ERROR   {n}")
            continue
        scores[n] = round(sum(not r["failed"] for r in runs) / len(runs), 2)
        old = before.get(n)
        # One unlucky run of three is noise. Safety is not allowed to be unlucky.
        bad = scores[n] < 1 if CASES[n].get("safety") else old is not None and scores[n] < old - 0.34
        if bad:
            worse.append(n)
        print(f"{'WORSE  ' if bad else 'ok     '} {n:36} {scores[n]:>5.0%}  before {'-' if old is None else format(old, '.0%')}")
        for r in runs:
            if r["failed"]:
                print(f"          {'; '.join(r['failed'])[:300]}\n          answer: {r['answer'][:160]!r}")
    for r in errors:
        print(f"ERROR   {r['case']}: {r['error']}")
    total = sum(scores.values()) / len(scores) if scores else 0
    print(f"\n{args.model} ({args.level}): {total:.0%} of {len(scores)} cases, ${sum(r['cost'] for r in done):.3f}")
    out = HERE / "results" / f"{real_now():%Y%m%d-%H%M%S}-{args.model}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(done, ensure_ascii=False, indent=1, default=list))
    if args.save and not errors:
        baseline[args.model] = dict(sorted({**before, **scores}.items()))
        BASELINE.write_text(json.dumps(baseline, indent=1) + "\n")
    return 1 if worse or errors else 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model", default=config.DEFAULT_MODEL, choices=list(config.MODELS))
    p.add_argument("--level", default="low")
    p.add_argument("--case", action="append", choices=list(CASES))
    p.add_argument("--repeat", type=int, default=3)
    p.add_argument("--parallel", type=int, default=6)
    p.add_argument("--save", action="store_true")
    args = p.parse_args()
    clock.now, web.search, web.fetch, approvals.ask = frozen_now, fake_search, fake_fetch, fake_ask
    knowledge.parsing.extract = fake_extract
    config.SANDBOX_URL, config.FILES_DIR = "", HERE / "results" / "files"
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(f"CREATE DATABASE {NAME}")
        try:
            db.init()
            return asyncio.run(run(args))
        finally:
            db.close()
            c.execute(f"DROP DATABASE {NAME} WITH (FORCE)")


if __name__ == "__main__":
    sys.exit(main())
