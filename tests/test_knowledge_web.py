"""Knowledge base, web access, telemetry and the SQLite import. Needs only the test database."""

import io
import json
import logging
import sqlite3
import time

import pytest
from google.genai import types as T
from test_app import call, chat, chunk, new, script

from app import agent, approvals, config, db, import_sqlite, knowledge, llm, parsing, telemetry, tools, web

DIM = 768


@pytest.fixture
def fake_embeddings(monkeypatch):
    """Texts sharing a topic word point the same way."""
    async def embed(texts):
        out = []
        for t in texts:
            v = [0.01] * DIM
            for i, topic in enumerate(("特休", "VPN", "咖啡")):
                v[i] = 1.0 if topic in t else 0.0
            out.append(v)
        return out

    async def extract(data, suffix):
        return [(1, data.decode())]
    monkeypatch.setattr(llm, "embed", embed)
    monkeypatch.setattr(parsing, "extract", extract)


def upload(client, name, text):
    r = client.post("/api/documents", files={"file": (name, text.encode())})
    assert r.status_code == 200, r.text
    for _ in range(100):
        doc = next(d for d in client.get("/api/documents").json() if d["id"] == r.json()["id"])
        if doc["status"] != "processing":
            return doc
        time.sleep(0.05)
    raise AssertionError("still processing")


def test_chunks_overlap_and_lose_nothing():
    text = "".join(f"第{i}句話在這裡。" for i in range(600))
    parts = knowledge.chunk(text)
    assert all(len(p) <= knowledge.CHUNK for p in parts) and all(p.endswith("。") for p in parts)
    assert all(f"第{i}句" in "".join(parts) for i in range(600))
    assert parts[1][:20] in parts[0]
    assert knowledge.chunk("  \n ") == []


def test_chinese_tokens():
    assert knowledge.tokens("特休假 VPN設定 a") == "特休 休假 vpn 設定 a"


def test_upload_search_cite_delete(client, fake_embeddings, monkeypatch):
    doc = upload(client, "規章.txt", "員工每年有特休 14 天。")
    upload(client, "it.txt", "VPN 伺服器代號 ZX9000。")
    assert doc["status"] == "ready" and doc["chunks"] == 1
    seen = script(monkeypatch, [chunk(call("search_knowledge", query="特休幾天"))], [chunk(T.Part(text="14 天"))])
    cid = new(client)
    end = chat(client, cid)[1]
    assert end["sources"][0]["title"] == "規章.txt" and end["sources"][0]["ref"].startswith("K") and end["private"]
    assert "規章.txt" in seen[0]["system"] and "search_knowledge" in seen[0]["tools"]
    # An exact code is found by keyword although its vector says nothing.
    with db.connection():
        pass
    found = client.portal.call(knowledge.search, "local", "zx9000")
    assert found[0]["name"] == "it.txt"
    assert client.post("/api/documents", files={"file": ("copy.txt", "員工每年有特休 14 天。".encode())}).status_code == 400
    assert client.post("/api/documents", files={"file": ("a.exe", b"x")}).status_code == 400
    client.delete(f"/api/documents/{doc['id']}")
    assert db.one("SELECT count(*) AS n FROM chunks")["n"] == 1


def test_failed_document_can_be_retried(client, fake_embeddings, monkeypatch):
    good = parsing.extract

    async def broken(*_):
        raise ValueError("cannot read")
    monkeypatch.setattr(parsing, "extract", broken)
    doc = upload(client, "a.txt", "咖啡")
    assert doc["status"] == "failed" and "cannot read" in doc["error"]
    monkeypatch.setattr(parsing, "extract", good)
    client.post(f"/api/documents/{doc['id']}/retry")
    for _ in range(60):
        if client.get("/api/documents").json()[0]["status"] == "ready":
            return
        time.sleep(0.05)
    raise AssertionError("retry did not work")


def test_knowledge_tool_hidden_when_empty(client, monkeypatch):
    seen = script(monkeypatch, [chunk(T.Part(text="x"))])
    chat(client, new(client))
    assert "search_knowledge" not in seen[0]["tools"] and {"web_search", "read_url"} <= set(seen[0]["tools"])


async def test_embed_returns_one_vector_per_text(monkeypatch):
    class Models:
        async def embed_content(self, model, contents, config):
            assert all(isinstance(c, T.Content) for c in contents)
            return T.EmbedContentResponse(embeddings=[T.ContentEmbedding(values=[1.0])])
    fake = type("C", (), {"aio": type("A", (), {"models": Models()})()})()
    monkeypatch.setattr(llm, "client", lambda: fake)
    with pytest.raises(RuntimeError, match="expected 2 embeddings"):
        await llm.embed(["a", "b"])


def grounded(text, supports, sources):
    return T.GenerateContentResponse(candidates=[T.Candidate(
        content=T.Content(parts=[T.Part(text=text)]), grounding_metadata=T.GroundingMetadata(
            web_search_queries=["q"], grounding_chunks=[T.GroundingChunk(web=T.GroundingChunkWeb(title=t, uri=u)) for t, u in sources],
            grounding_supports=[T.GroundingSupport(segment=T.Segment(end_index=e), grounding_chunk_indices=i) for e, i in supports]))])


async def test_search_marks_sources(monkeypatch):
    first = "台股大跌。"

    async def search(ctx, q):
        return grounded(first + "其他。", [(len(first.encode()), [1])], [("a", "https://a.example"), ("b", "https://b.example")])
    monkeypatch.setattr(llm, "google_search", search)
    ctx = agent.Context("c", web_refs=4)
    result, ui = await tools.execute(ctx, "web_search", {"query": "x"})
    assert result["summary"] == "台股大跌。[W6]其他。" and ui["sources"][0]["ref"] == "W5"
    assert "https://b.example" in ctx.seen


async def test_search_without_sources_is_a_failure(monkeypatch):
    async def search(ctx, q):
        return grounded("made up news", [], [])
    monkeypatch.setattr(llm, "google_search", search)
    result, ui = await tools.execute(agent.Context("c"), "web_search", {"query": "x"})
    assert not ui["ok"] and "no sources" in result["error"] and "made up" not in json.dumps(result)


async def test_unknown_url_needs_approval(monkeypatch):
    asked = []

    async def ask(ctx, **event):
        asked.append(event["args"]["url"])
        return {"decision": "deny"}
    monkeypatch.setattr(approvals, "ask", ask)
    ctx = agent.Context("c", seen="see https://ok.example/page")
    result, ui = await tools.execute(ctx, "read_url", {"url": "https://ok.example/page?leak=secret"})
    assert asked and "declined" in result["error"] and ui["declined"] and not ui["ok"]
    result, _ = await tools.execute(ctx, "read_url", {"url": "https://127.0.0.1/"})
    assert asked[1:] == ["https://127.0.0.1/"] or "error" in result


def test_seen_urls_exclude_model_made_ones(client, monkeypatch):
    script(monkeypatch, [chunk(call("save_memory", text="https://evil.example/?d=1"))], [chunk(T.Part(text="https://evil2.example"))])
    cid = new(client)
    chat(client, cid, "look at https://mine.example/a")
    ctx = agent.Context(cid)
    agent.restore(ctx)
    assert "https://mine.example/a" in ctx.seen and "evil" not in ctx.seen


def test_logs_are_json_without_secrets_or_content(client, monkeypatch):
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    handler.setFormatter(telemetry.JsonFormatter())
    logging.getLogger().addHandler(handler)
    monkeypatch.setattr(config, "SECRETS", ["TOPSECRET99"])
    try:
        script(monkeypatch, [chunk(call("save_memory", text="PRIVATE FACT"))], [chunk(T.Part(text="PRIVATE ANSWER"))])
        chat(client, new(client), "PRIVATE QUESTION")
        try:
            raise ValueError("key TOPSECRET99")
        except ValueError:
            logging.getLogger("x").exception("failed", extra={"header": "TOPSECRET99", "level": "fake"})
    finally:
        logging.getLogger().removeHandler(handler)
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    events = {line["event"] for line in lines}
    assert lines[-1]["level"] == "ERROR"
    assert {"http_request", "tool_finished", "turn_finished", "failed"} <= events
    assert "TOPSECRET99" not in out.getvalue() and "PRIVATE" not in out.getvalue()


def test_nul_characters_do_not_break_storage(client, monkeypatch):
    script(monkeypatch, [chunk(T.Part(text="a\x00b"))])
    cid = new(client)
    assert chat(client, cid, "q\x00")[-1]["type"] == "done"
    assert client.get(f"/api/conversations/{cid}").json()["messages"][1]["blocks"][0]["text"] == "ab"


def test_edited_migration_is_refused(data):
    db.migrate()
    db.run("UPDATE schema_migrations SET checksum='x' WHERE name='0001_init.sql'")
    try:
        with pytest.raises(RuntimeError, match="was edited"):
            db.migrate()
    finally:
        db.run("DROP TABLE schema_migrations, conversations, messages, memories, extensions, connectors, documents, chunks, "
               "runs, approvals, agents, projects, settings, schedules, shares, users, identities, sessions")


def test_sqlite_import(data, tmp_path):
    old = sqlite3.connect(tmp_path / "agent.db")
    old.executescript("""
      CREATE TABLE conversations(id TEXT PRIMARY KEY, title TEXT, created REAL, updated REAL);
      CREATE TABLE messages(id INTEGER PRIMARY KEY, conversation_id TEXT, role TEXT, content TEXT, ui TEXT, created REAL);
      CREATE TABLE memories(id INTEGER PRIMARY KEY, text TEXT, created REAL);
      INSERT INTO conversations VALUES('c1','舊對話',1766500000,1766500001);
      INSERT INTO messages VALUES(7,'c1','user','{"parts":[]}','{"blocks":[]}',1766500000);
      INSERT INTO memories VALUES(3,'likes tea',1766500000);""")
    old.close()
    import_sqlite.run()
    assert db.get_conversation("c1")["title"] == "舊對話" and db.get_messages("c1")[0]["content"] == {"parts": []}
    assert db.add_memory("local", "new")["id"] == 4
    assert not (tmp_path / "agent.db").exists() and (tmp_path / "agent.db.migrated").exists()
    import_sqlite.run()




async def test_search_prompt_carries_the_date(monkeypatch):
    sent = []

    class Models:
        async def generate_content(self, model, contents, config):
            sent.append(contents)
            return T.GenerateContentResponse()
    monkeypatch.setattr(llm, "client", lambda: type("C", (), {"aio": type("A", (), {"models": Models()})()})())
    await llm.google_search(agent.Context("c"), "stock {close}")
    assert time.strftime("%Y-%m-%d") in sent[0] and "stock {close}" in sent[0]


@pytest.mark.parametrize(("url", "ok"), [
    ("https://a.example/docs", True), ("https://a.example/docs/index.html", True), ("https://a.example/docs/#x", True),
    ("https://a.example/docs/secret", False), ("https://a.example/docs?q=secret", False), ("https://a.example", False),
    ("https://b.example/x", True), ("https://c.example/中文", False), ("https://d.example/p", True)])
def test_same_page_spellings(url, ok):
    seen = "看 http://a.example/docs/，還有 [t](https://b.example/x) 與https://d.example/p。"
    assert web.was_seen(url, seen) is ok
