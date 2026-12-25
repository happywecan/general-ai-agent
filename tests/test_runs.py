"""Branches, joining a stream, surviving a restart, and custom agents."""
import asyncio
import json

import psycopg
import pytest
from conftest import ADMIN, NAME
from google.genai import types as T
from test_app import call, chat, chunk, new, script
from test_knowledge_web import fake_embeddings  # noqa: F401
from test_workspace import texts, view

from app import agent, approvals, config, db, knowledge, tools, turns

MODEL = {"model": config.DEFAULT_MODEL, "level": "low"}


def shown(client, cid):
    return [m["blocks"][0]["text"] for m in view(client, cid)["messages"]]


# --- branches ------------------------------------------------------------
def test_switch_between_versions(client, monkeypatch):
    seen = script(monkeypatch, *[[chunk(T.Part(text=f"a{i}"))] for i in range(1, 9)])
    cid = new(client)
    chat(client, cid, "one")
    chat(client, cid, "two")
    second = view(client, cid)["messages"][2]["id"]
    chat(client, cid, "TWO", replace=second)
    chat(client, cid, "three")
    assert shown(client, cid) == ["one", "a1", "TWO", "a3", "three", "a4"]
    versions = view(client, cid)["messages"][2]["versions"]
    assert len(versions) == 2 and versions[0] == second
    client.post(f"/api/conversations/{cid}/branch", json={"message_id": second})
    assert shown(client, cid) == ["one", "a1", "two", "a2"]
    chat(client, cid, "more")
    assert "TWO" not in "".join(texts(c) for c in seen[-1]["contents"])  # the model sees only this path
    client.post(f"/api/conversations/{cid}/branch", json={"message_id": versions[1]})
    assert shown(client, cid)[-1] == "a4"  # back at the end of the other branch
    other = new(client)
    assert client.post(f"/api/conversations/{other}/branch", json={"message_id": second}).status_code == 404


def test_regenerate_adds_a_version_of_the_answer(client, monkeypatch):
    seen = script(monkeypatch, [chunk(T.Part(text="a1"))], [chunk(T.Part(text="a2"))])
    cid = new(client)
    chat(client, cid, "q")
    user = view(client, cid)["messages"][0]["id"]
    chat(client, cid, "", regenerate=user)
    after = view(client, cid)["messages"]
    assert [m["blocks"][0]["text"] for m in after] == ["q", "a2"] and len(after[1]["versions"]) == 2
    assert after[0]["versions"] == [] and len(seen[1]["contents"]) == 1


def test_old_conversations_become_trees(database):
    files = sorted(db.MIGRATIONS.glob("*.sql"))
    url = ADMIN.rsplit("/", 1)[0] + "/" + NAME
    with psycopg.connect(url, autocommit=True, options="-c search_path=old,public") as c:
        c.execute("DROP SCHEMA IF EXISTS old CASCADE; CREATE SCHEMA old")
        try:
            for f in files[:3]:
                c.execute(f.read_text())
            c.execute("INSERT INTO conversations (id, title, summary, summary_until) VALUES ('c', 't', 'S', 2)")
            c.execute("INSERT INTO settings VALUES ('instructions', 'be brief')")
            # 1 2 | 3 4 (replaced at minute 5) | 5 6 written after
            for i, (minute, replaced) in enumerate([(1, None), (1, None), (2, 5), (2, 5), (6, None), (6, None)]):
                c.execute("INSERT INTO messages (conversation_id, role, content, ui, created, replaced) VALUES ('c', %s, '{}', '{}', "
                          "timestamptz '2026-01-01' + %s * interval '1 minute', timestamptz '2026-01-01' + %s * interval '1 minute')",
                          (["user", "model"][i % 2], minute, replaced))
            for f in files[3:]:
                c.execute(f.read_text())
            assert c.execute("SELECT id, parent_id FROM messages ORDER BY id").fetchall() == [
                (1, None), (2, 1), (3, 2), (4, 3), (5, 2), (6, 5)]
            assert c.execute("SELECT leaf_id, user_id FROM conversations").fetchone() == (6, "local")
            assert c.execute("SELECT id FROM messages WHERE summary='S'").fetchone() == (2,)
            assert c.execute("SELECT instructions FROM users").fetchone() == ("be brief",)
        finally:
            c.execute("DROP SCHEMA old CASCADE")


# --- streams -------------------------------------------------------------
async def test_joining_late_misses_nothing(data, monkeypatch):
    gate = asyncio.Event()

    async def stream(*_, **__):
        yield chunk(T.Part(text="a"))
        await gate.wait()
        yield chunk(T.Part(text="b"))
    monkeypatch.setattr(agent.llm, "stream", stream)
    cid = db.create_conversation("local")["id"]
    _, run = turns.start(cid, "hi", **MODEL)
    early = asyncio.create_task(collect(run))
    await asyncio.sleep(0.05)
    late = asyncio.create_task(collect(run, 1))
    gate.set()
    assert [e.get("text") for e in await early][:2] == ["a", "b"] and [e.get("text") for e in await late][:1] == ["b"]
    assert not turns.running and not db.rows("SELECT * FROM runs")


async def collect(run, after=0):
    return [e async for e in run.follow(after)]


# --- restart -------------------------------------------------------------
@pytest.fixture
def plugin(monkeypatch):
    """A tool that changes something outside, and may need an approval first."""
    done = []

    async def write(ctx, text):
        if text == "ask":
            if (await approvals.ask(ctx, name="write"))["decision"] == "deny":
                return {"error": "declined"}, {"declined": True}
        done.append(text)
        if text == "slow":
            await asyncio.sleep(30)
        return {"written": text}, {}
    monkeypatch.setitem(tools.BUILTIN, "write", (write, "Writes", tools.obj(["text"], text=tools.s("x"))))
    return done


async def restart():
    await turns.suspend_all()
    assert not turns.running
    turns.resume_all()


async def finish(cid):
    await turns.running[cid].task
    messages = db.get_messages(cid)
    return json.dumps(messages[2]["content"]) if len(messages) > 2 else "", messages[-1]["ui"]["blocks"][0]["text"]


async def test_approval_survives_a_restart(data, monkeypatch, plugin):
    script(monkeypatch, [chunk(T.Part(text="let me"), call("write", text="first"), call("write", text="ask"))],
           [chunk(T.Part(text="end"))])
    cid = db.create_conversation("local")["id"]
    turns.start(cid, "hi", **MODEL)
    await asyncio.sleep(0.05)
    [before] = approvals.waiting(cid)
    await restart()
    await asyncio.sleep(0.05)
    [after] = approvals.waiting(cid)
    assert after == before and plugin == ["first"]  # same question, and the finished call did not run again
    kinds = [e["type"] for e in turns.running[cid].events]
    assert kinds == ["text", "tool_end", "tool_start", "approval"]  # a page that joins now sees the whole step
    assert approvals.answer(cid, after["id"], {"decision": "once"})
    result, last = await finish(cid)
    assert plugin == ["first", "ask"] and last == "end" and '"written": "ask"' in result
    assert not db.rows("SELECT * FROM runs") and not db.rows("SELECT * FROM approvals")


async def test_interrupted_write_is_never_repeated(data, monkeypatch, plugin):
    script(monkeypatch, [chunk(call("write", text="slow"))], [chunk(T.Part(text="end"))])
    cid = db.create_conversation("local")["id"]
    turns.start(cid, "hi", **MODEL)
    await asyncio.sleep(0.05)
    await restart()
    result, last = await finish(cid)
    assert plugin == ["slow"] and "outcome is unknown" in result and last == "end"


async def test_approved_but_interrupted_is_not_repeated(data, monkeypatch, plugin):
    script(monkeypatch, [chunk(call("write", text="ask"))], [chunk(T.Part(text="end"))])
    cid = db.create_conversation("local")["id"]
    turns.start(cid, "hi", **MODEL)
    await asyncio.sleep(0.05)
    db.run("UPDATE approvals SET decision='{\"decision\": \"once\"}'")  # answered, then the process died
    await restart()
    result, _ = await finish(cid)
    assert plugin == [] and "outcome is unknown" in result


async def test_model_call_is_simply_repeated(data, monkeypatch):
    calls = []

    async def stream(model, level, system, contents, declarations, force=None):
        calls.append(len(contents))
        yield chunk(T.Part(text="half"))
        if len(calls) == 1:
            await asyncio.sleep(30)
        yield chunk(T.Part(text=" done"))
    monkeypatch.setattr(agent.llm, "stream", stream)
    cid = db.create_conversation("local")["id"]
    turns.start(cid, "hi", **MODEL)
    await asyncio.sleep(0.05)
    await restart()
    _, last = await finish(cid)
    assert last == "half done" and calls == [1, 1] and len(db.get_messages(cid)) == 2


async def test_a_turn_that_keeps_crashing_is_given_up(data, monkeypatch, plugin):
    script(monkeypatch, [chunk(call("write", text="ask"))])
    cid = db.create_conversation("local")["id"]
    turns.start(cid, "hi", **MODEL)
    for _ in range(turns.MAX_ATTEMPTS):
        await asyncio.sleep(0.05)
        await restart()
    assert not turns.running and not db.rows("SELECT * FROM runs")
    assert "多次中斷" in db.get_messages(cid)[-1]["ui"]["blocks"][0]["text"]


async def test_stop_is_final(data, monkeypatch, plugin):
    script(monkeypatch, [chunk(call("write", text="ask"))])
    cid = db.create_conversation("local")["id"]
    turns.start(cid, "hi", **MODEL)
    await asyncio.sleep(0.05)
    await turns.stop(cid)
    turns.resume_all()
    assert not turns.running and "已停止" in db.get_messages(cid)[-1]["ui"]["blocks"][0]["text"]


# --- custom agents -------------------------------------------------------
def test_agent_limits_tools_and_brings_its_instructions(client, monkeypatch):
    seen = script(monkeypatch, [chunk(call("run_python", code="1"))], [chunk(T.Part(text="x"))])
    client.put("/api/instructions", json={"text": "STANDING"})
    db.add_memory("local", "MEMORY")
    a = client.post("/api/agents", json={"name": "Finder", "instructions": "ONLY FACTS", "tools": ["web"]}).json()
    cid = client.post("/api/conversations", json={"agent_id": a["id"]}).json()["id"]
    end = chat(client, cid)[1]
    assert "may not use run_python" in end["result"]["error"]  # refused even when the model asks for it anyway
    assert set(seen[0]["tools"]) == {"web_search", "read_url", "deep_research"}
    assert "ONLY FACTS" in seen[0]["system"] and "STANDING" in seen[0]["system"] and "MEMORY" not in seen[0]["system"]
    client.put(f"/api/agents/{a['id']}", json={"name": "Finder", "instructions": "CHANGED", "tools": []})
    chat(client, cid)
    assert "CHANGED" in seen[2]["system"] and seen[2]["tools"] == []
    client.delete(f"/api/agents/{a['id']}")
    chat(client, cid)
    assert "CHANGED" not in seen[3]["system"] and "run_python" in seen[3]["tools"]
    for bad in ({"tools": ["root"]}, {"connectors": ["x"]}, {"model": "gpt"}):
        assert client.post("/api/agents", json={"name": "x", **bad}).status_code == 400


def test_agent_documents_stay_with_the_agent(client, fake_embeddings):  # noqa: F811
    a, b = (client.post("/api/agents", json={"name": n}).json()["id"] for n in "AB")
    client.post(f"/api/documents?agent_id={a}", files={"file": ("a.md", "VPN 設定".encode())})
    for _ in range(100):
        if client.get(f"/api/documents?agent_id={a}").json()[0]["status"] == "ready":
            break
        client.portal.call(asyncio.sleep, 0.05)

    def found(gid):
        return [r["name"] for r in client.portal.call(knowledge.search, "local", "VPN", None, gid)]
    assert found(a) == ["a.md"] and found(b) == [] and found(None) == []
    assert client.get("/api/documents").json() == []
