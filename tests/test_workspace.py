"""Editing, summaries, instructions, projects, documents, research, schedules and sharing."""
import asyncio
import json
from datetime import datetime, timedelta

import pytest
from google.genai import types as T
from test_app import call, chat, chunk, new, script
from test_knowledge_web import fake_embeddings, upload  # noqa: F401

from app import agent, approvals, clock, config, db, llm, research, scheduler, schedules, tools, turns, web


def view(client, cid):
    return client.get(f"/api/conversations/{cid}").json()


def texts(content):
    return " ".join(p.text or "" for p in content.parts)


# --- edit and regenerate -------------------------------------------------
def test_edit_replaces_everything_after_it(client, monkeypatch):
    seen = script(monkeypatch, [chunk(T.Part(text="x"))])
    cid = new(client)
    for t in ("one", "two", "three"):
        chat(client, cid, t)
    second = view(client, cid)["messages"][2]
    r = client.post(f"/api/conversations/{cid}/chat", json={"text": "TWO", "replace": second["id"]})
    assert int(r.headers["x-message-id"]) > second["id"]
    assert [m["blocks"][0]["text"] for m in view(client, cid)["messages"]] == ["one", "x", "TWO", "x"]
    assert [texts(c)[-3:] for c in seen[-1]["contents"]][::2] == ["one", "TWO"]
    assert db.one("SELECT count(*) AS n FROM messages")["n"] == 8  # hidden, not lost


def test_automatic_title_follows_the_edit(client, monkeypatch):
    script(monkeypatch, [chunk(T.Part(text="x"))])
    cid = new(client)
    chat(client, cid, "old")
    chat(client, cid, "new", replace=view(client, cid)["messages"][0]["id"])
    assert view(client, cid)["title"] == "new"
    client.patch(f"/api/conversations/{cid}", json={"title": "Mine"})
    chat(client, cid, "newer", replace=view(client, cid)["messages"][0]["id"])
    assert view(client, cid)["title"] == "Mine"


def test_only_own_visible_user_messages_can_be_replaced(client, monkeypatch):
    script(monkeypatch, [chunk(T.Part(text="x"))])
    cid, other = new(client), new(client)
    chat(client, cid)
    chat(client, other)
    user, answer = view(client, cid)["messages"]
    for target, message in ((other, user), (cid, answer)):
        assert client.post(f"/api/conversations/{target}/chat",
                           json={"text": "x", "replace": message["id"]}).status_code == 400
    assert len(view(client, cid)["messages"]) == len(view(client, other)["messages"]) == 2


# --- summary -------------------------------------------------------------
@pytest.fixture
def short_history(monkeypatch):
    monkeypatch.setattr(config, "MAX_HISTORY_TURNS", 4)
    monkeypatch.setattr(config, "HISTORY_KEEP", 2)
    prompts = []

    async def generate(ctx, model, prompt, schema=None):
        prompts.append(prompt)
        return f"SUMMARY{len(prompts)}"
    monkeypatch.setattr(llm, "generate", generate)
    return prompts


def test_long_conversations_are_summarized(client, monkeypatch, short_history):
    seen = script(monkeypatch, [chunk(T.Part(text="x"))])
    cid = new(client)
    for i in range(4):
        chat(client, cid, f"m{i}")
    assert not short_history
    assert chat(client, cid, "m4")[0]["type"] == "status"
    assert "m2" in short_history[0] and "m3" not in short_history[0]
    sent = seen[-1]["contents"]
    assert sent[0].role == "user" and "SUMMARY1" in texts(sent[0]) and "m3" in texts(sent[0]) and len(sent) == 3
    for i in range(5, 8):
        chat(client, cid, f"m{i}")
    assert len(short_history) == 2 and "SUMMARY1" in short_history[1]  # the old summary is merged
    assert len(view(client, cid)["messages"]) == 16  # the user still sees everything


def test_editing_summarized_text_forgets_the_summary(client, monkeypatch, short_history):
    script(monkeypatch, [chunk(T.Part(text="x"))])
    cid = new(client)
    for i in range(5):
        chat(client, cid, f"m{i}")
    first = view(client, cid)["messages"][0]
    chat(client, cid, "fresh", replace=first["id"])
    after = view(client, cid)
    assert after["summary"] == "" and after["summary_until"] == 0 and len(after["messages"]) == 2


def test_few_but_huge_turns_are_summarized(client, monkeypatch, short_history):
    script(monkeypatch, [chunk(T.Part(text="x"))])
    monkeypatch.setattr(config, "MAX_HISTORY_CHARS", 5000)
    monkeypatch.setattr(config, "HISTORY_KEEP_CHARS", 1000)
    cid = new(client)
    chat(client, cid, "z" * 6000)
    assert not short_history  # nothing older to summarize
    chat(client, cid, "next")
    assert len(short_history) == 1


# --- instructions and projects -------------------------------------------
def test_instructions_and_project_reach_the_prompt(client, monkeypatch, fake_embeddings):  # noqa: F811
    seen = script(monkeypatch, [chunk(T.Part(text="x"))])
    client.put("/api/instructions", json={"text": "Answer like a pirate"})
    p = client.post("/api/projects", json={"name": "Alpha", "instructions": "Use euros"}).json()
    inside = client.post("/api/conversations", json={"project_id": p["id"]}).json()["id"]
    chat(client, inside)
    chat(client, new(client))
    assert all("pirate" in s["system"] for s in seen)
    assert "Use euros" in seen[0]["system"] and "Use euros" not in seen[1]["system"]
    client.patch(f"/api/conversations/{inside}", json={"project_id": None})
    chat(client, inside)
    assert "Use euros" not in seen[2]["system"]


def test_project_documents_stay_in_the_project(client, monkeypatch, fake_embeddings):  # noqa: F811
    a, b = (client.post("/api/projects", json={"name": n}).json()["id"] for n in "AB")
    for pid in (a, b):  # the same file may be in both
        r = client.post(f"/api/documents?project_id={pid}", files={"file": ("secret.md", "VPN 密碼規則".encode())})
        assert r.status_code == 200
    assert client.post(f"/api/documents?project_id={a}", files={"file": ("x.md", "VPN 密碼規則".encode())}).status_code == 400
    upload(client, "shared.md", "VPN 一般說明")
    for _ in range(100):
        if all(d["status"] == "ready" for p in (a, b) for d in client.get(f"/api/documents?project_id={p}").json()):
            break
        client.portal.call(asyncio.sleep, 0.05)

    def found(pid):
        from app import knowledge
        return sorted(r["name"] for r in client.portal.call(knowledge.search, "local", "VPN", pid))
    assert found(None) == ["shared.md"] and found(a) == ["secret.md", "shared.md"]
    assert client.get("/api/documents").json()[0]["name"] == "shared.md"
    cid = client.post("/api/conversations", json={"project_id": a}).json()["id"]
    client.delete(f"/api/projects/{a}")
    assert view(client, cid)["project_id"] is None
    assert db.one("SELECT count(*) AS n FROM documents")["n"] == 2


# --- documents and preview -----------------------------------------------
async def test_document_tools(data):
    ctx = agent.Context(db.create_conversation("local")["id"], user_id="local")
    _, ui = await tools.execute(ctx, "write_document", {"filename": "a.html", "content": "<b>hi</b> x x"})
    assert ui["ok"] and ui["preview"] == "a.html"
    r, ui = await tools.execute(ctx, "edit_document", {"filename": "a.html", "old_text": "x", "new_text": "y"})
    assert not ui["ok"] and "2 times" in r["error"]
    await tools.execute(ctx, "edit_document", {"filename": "a.html", "old_text": "hi", "new_text": "yo"})
    assert (await tools.execute(ctx, "read_document", {"filename": "a.html"}))[0]["content"] == "<b>yo</b> x x"
    for name in ("../../x.html", "run.exe", "missing.md"):
        assert not (await tools.execute(ctx, "read_document", {"filename": name}))[1]["ok"]


def test_preview_is_isolated(client, monkeypatch):
    script(monkeypatch, [chunk(call("write_document", filename="p.html", content="<script>1</script>"))],
           [chunk(T.Part(text="ok"))])
    cid = new(client)
    chat(client, cid)
    url = f"/api/conversations/{cid}/files/p.html"
    assert client.get(url + "/preview").status_code == 403  # as a full page it could navigate away with data
    r = client.get(url + "/preview", headers={"sec-fetch-dest": "iframe"})
    csp = r.headers["content-security-policy"]
    assert "sandbox allow-scripts;" in csp and "default-src 'none'" in csp and "allow-same-origin" not in csp
    assert "attachment" in client.get(url).headers["content-disposition"]
    assert "frame-src 'self'" in client.get("/").headers["content-security-policy"]
    assert client.put(url + "/content", json={"content": "new"}).status_code == 200
    assert client.get(url + "/content").json()["content"] == "new"


# --- research ------------------------------------------------------------
async def test_research_runs_two_rounds_and_survives_failures(data, monkeypatch):
    asked = []

    async def search(ctx, q):
        asked.append(q)
        if q == "bad":
            raise ValueError("no sources")
        ctx.web_refs += 1
        ref = f"W{ctx.web_refs}"
        return {"summary": f"{q} [{ref}]", "sources": [{"ref": ref, "title": q, "url": f"https://e.example/{ref}"}]}, [q]

    async def fetch(url):
        return url, "t", "page " * 5000

    async def generate(ctx, model, prompt, schema=None):
        return json.dumps(["gap"])
    monkeypatch.setattr(web, "search", search)
    monkeypatch.setattr(web, "fetch", fetch)
    monkeypatch.setattr(llm, "generate", generate)
    events = []
    ctx = agent.Context(db.create_conversation("local")["id"], events.append, user_id="local")
    args = {"topic": "t", "questions": ["a", "bad", "c"]}
    assert not (await tools.execute(ctx, "deep_research", args))[1]["ok"] and not asked  # not switched on
    ctx.research = True
    result, ui = await tools.execute(ctx, "deep_research", args)
    assert sorted(asked) == ["a", "bad", "c", "gap"]
    assert sorted(s["ref"] for s in ui["sources"]) == ["W1", "W2", "W3"]
    assert "error" in result["notes"][1] and len(result["notes"][0]["pages"][0]["content"]) == research.PAGE_TEXT
    assert "https://e.example/W3" in ctx.seen and any(e["type"] == "tool_progress" for e in events)
    assert not (await tools.execute(ctx, "deep_research", args))[1]["ok"]  # once per message


def test_research_forces_the_tool_only_once(client, monkeypatch):
    forced = []

    async def stream(model, level, system, contents, declarations, force=None):
        forced.append(force)
        yield chunk(call("list_schedules")) if len(forced) == 1 else chunk(T.Part(text="x"))
    monkeypatch.setattr(llm, "stream", stream)
    cid = new(client)
    chat(client, cid, research=True)
    chat(client, cid)
    assert forced == ["deep_research", None, None]


# --- schedules -----------------------------------------------------------
@pytest.mark.parametrize(("repeat", "after", "expected"), [
    ("once", "2027-01-29T08:00", None),
    ("daily", "2027-01-29T08:00", "2027-01-30T08:00"),
    ("daily", "2027-02-10T07:59", "2027-02-10T08:00"),
    ("weekdays", "2027-01-29T08:00", "2027-02-01T08:00"),
    ("weekly", "2027-01-29T08:00", "2027-02-05T08:00"),
])
def test_next_run(repeat, after, expected):
    got = schedules.next_run(datetime(2027, 1, 29, 8).astimezone(), repeat, datetime.fromisoformat(after).astimezone())
    assert got == (expected and datetime.fromisoformat(expected).astimezone())


def test_monthly_on_the_31st_uses_the_last_day_and_returns():
    first = datetime(2027, 1, 31, 8).astimezone()
    feb = schedules.next_run(first, "monthly", first)
    assert (feb.month, feb.day) == (2, 28) and schedules.next_run(first, "monthly", feb).day == 31


async def test_model_cannot_schedule_without_approval(data, monkeypatch):
    answers = ["deny", "once"]

    async def ask(ctx, **event):
        assert event["reason"] == "schedule"
        return {"decision": answers.pop(0)}
    monkeypatch.setattr(approvals, "ask", ask)
    ctx = agent.Context(db.create_conversation("local")["id"], user_id="local", model=config.DEFAULT_MODEL, level="low", connector_ids=["c1"])
    monkeypatch.setattr(clock, "now", lambda: datetime(2026, 12, 24, 0, 38).astimezone())
    args = {"title": "News", "prompt": "Summarize news", "repeat": "daily", "time_of_day": "08:00"}
    assert (await tools.execute(ctx, "create_schedule", args))[1]["declined"] and not schedules.rows("local")
    assert (await tools.execute(ctx, "create_schedule", args))[1]["ok"]
    [row] = schedules.rows("local")
    assert row["connectors"] == ["c1"]
    assert row["next_run"].astimezone().isoformat()[:16] == "2026-12-24T08:00"  # today, not tomorrow
    answers.append("once")
    r, _ = await tools.execute(ctx, "create_schedule", {**args, "repeat": "once", "time_of_day": "00:10"})
    assert r["next_run"].startswith("2026-12-25T00:10")
    assert not (await tools.execute(ctx, "create_schedule", {**args, "repeat": "weekly"}))[1]["ok"]
    past = {**args, "repeat": "once", "start_date": "2020-01-01"}
    assert "past" in (await tools.execute(ctx, "create_schedule", past))[0]["error"]
    assert (await tools.execute(ctx, "stop_schedule", {"schedule_id": row["id"]}))[1]["ok"]
    assert not next(r for r in schedules.rows("local") if r["id"] == row["id"])["enabled"]


def test_due_schedule_runs_once_in_its_own_conversation(client, monkeypatch):
    seen = script(monkeypatch, [chunk(T.Part(text="news"))])
    made = client.post("/api/schedules", json={"title": "News", "prompt": "Get news", "repeat": "daily",
                       "first_run": (datetime.now() + timedelta(hours=1)).isoformat()}).json()
    assert schedules.claim() is None  # not due
    db.run("UPDATE schedules SET next_run=now() - interval '3 days'")  # the machine was off
    row = schedules.claim()
    assert row["id"] == made["id"] and schedules.claim() is None

    async def launch():
        cid = scheduler.launch(row)
        await turns.running[cid].task
        return cid
    cid = client.portal.call(launch)
    assert view(client, cid)["title"] == "News" and "not present" in texts(seen[0]["contents"][0])
    row = schedules.rows("local")[0]
    assert row["enabled"] and row["conversation_id"] == cid and row["next_run"] > datetime.now().astimezone()


# --- sharing -------------------------------------------------------------
def test_share_is_a_private_free_snapshot(client, monkeypatch):
    script(monkeypatch, [chunk(call("save_memory", text="tool secret"))],
           [chunk(T.Part(text="thinking secret", thought=True)), chunk(T.Part(text="public [K1] and [W1]"))])
    cid = new(client)
    chat(client, cid, "question")
    token = client.post(f"/api/conversations/{cid}/share").json()["token"]
    chat(client, cid, "later message")

    def shared(t):
        return client.get("/api/shared", headers={"X-Share-Token": t})
    body = shared(token).text
    assert "question" in body and "public and [W1]" in body
    assert not any(s in body for s in ("secret", "later message", "K1", cid))
    assert client.post(f"/api/conversations/{cid}/share").json()["token"] == token
    assert "later message" in shared(token).text
    assert "## 你" in client.get(f"/api/conversations/{cid}/export").text
    client.delete(f"/api/conversations/{cid}/share")
    assert shared(token).status_code == 404 and shared("").status_code == 404
