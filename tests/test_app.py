"""No network, no Docker, no API key needed."""
import json

import pytest
from google.genai import types as T

from app import agent, config, db, extensions, files, llm, safe_http, tools

SCHEMA = json.dumps({"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]})


def chunk(*parts, finish=None):
    return T.GenerateContentResponse(
        candidates=[T.Candidate(content=T.Content(role="model", parts=list(parts)), finish_reason=finish)],
        usage_metadata=T.GenerateContentResponseUsageMetadata(
            prompt_token_count=100, candidates_token_count=10, cached_content_token_count=40))


def script(monkeypatch, *steps):
    seen = []

    async def fake(model, level, system, contents, declarations):
        seen.append({"system": system, "contents": list(contents), "tools": [d.name for d in declarations]})
        for c in steps[min(len(seen), len(steps)) - 1]:
            yield c
    monkeypatch.setattr(llm, "stream", fake)
    return seen


def call(name, /, **args):
    return T.Part(function_call=T.FunctionCall(id="c1", name=name, args=args), thought_signature=b"\xff\x00sig")


def chat(client, cid, text="hi", **kw):
    r = client.post(f"/api/conversations/{cid}/chat", json={"text": text, **kw})
    assert r.status_code == 200, r.text
    return [json.loads(e[6:]) for e in r.text.strip().split("\n\n")]


def new(client):
    return client.post("/api/conversations").json()["id"]


def test_tool_loop_persists_and_replays_signature(client, monkeypatch):
    seen = script(monkeypatch, [chunk(call("save_memory", text="likes tea"))],
                  [chunk(T.Part(text="do")), chunk(T.Part(text="ne"))])
    cid = new(client)
    events = chat(client, cid)
    assert [e["type"] for e in events] == ["tool_start", "tool_end", "text", "text", "usage", "done"]
    assert events[4]["input"] == 200 and events[4]["cached"] == 80
    assert db.list_memories("local")[0]["text"] == "likes tea"
    chat(client, cid, "again")
    replay = seen[2]["contents"]
    assert replay[1].parts[0].thought_signature == b"\xff\x00sig"
    assert replay[2].parts[0].function_response.id == "c1"
    assert replay[3].parts[0].text == "done"
    assert "likes tea" in seen[2]["system"]
    view = client.get(f"/api/conversations/{cid}").json()
    assert view["title"] == "hi" and [m["role"] for m in view["messages"]][:4] == ["user", "model", "tool", "model"]


def test_prompt_prefix_is_stable_for_caching(client, monkeypatch):
    seen = script(monkeypatch, [chunk(T.Part(text="x"))])
    cid = new(client)
    chat(client, cid)
    chat(client, cid)
    assert seen[0]["system"] == seen[1]["system"] and seen[0]["tools"] == seen[1]["tools"]
    assert seen[1]["contents"][0] == seen[0]["contents"][0]


def test_history_is_trimmed_in_blocks(client, monkeypatch):
    script(monkeypatch, [chunk(T.Part(text="x"))])
    monkeypatch.setattr(config, "MAX_HISTORY_TURNS", 4)
    monkeypatch.setattr(config, "HISTORY_DROP", 2)
    cid = new(client)
    sizes = []
    for i in range(7):
        chat(client, cid, f"m{i}")
        h = agent.build_history(cid)
        assert h[0].role == "user"
        sizes.append(sum(c.role == "user" for c in h))
    assert sizes == [1, 2, 3, 4, 3, 4, 3]


def test_step_limit_and_errors(client, monkeypatch):
    script(monkeypatch, [chunk(call("nope"))])
    events = chat(client, new(client))
    assert sum(e["type"] == "tool_end" and not e["ok"] for e in events) == config.MAX_STEPS
    assert "上限" in events[-3]["text"]

    monkeypatch.setattr(config, "SECRETS", ["SECRET"])

    async def boom(*_):
        raise RuntimeError("bad SECRET")
        yield
    monkeypatch.setattr(llm, "stream", boom)
    cid = new(client)
    events = chat(client, cid)
    assert events[0]["type"] == "error" and events[0]["message"] == "RuntimeError: bad ***"
    assert client.get(f"/api/conversations/{cid}").json()["running"] is False


def test_extension_needs_human_approval(client, monkeypatch):
    seen = script(monkeypatch, [chunk(call("create_skill", name="note_style", description="Formats notes",
                                          instructions="Always use bullet points."))], [chunk(T.Part(text="ok"))])
    cid = new(client)
    end = chat(client, cid)[1]
    assert end["ok"] and "note_style" not in seen[1]["system"]
    client.post(f"/api/extensions/{end['extension_id']}/status", json={"status": "enabled"})
    chat(client, cid)
    assert "note_style" in seen[2]["system"]
    assert not any("approve" in n or "enable" in n for n in tools.BUILTIN)


async def test_draft_and_disabled_plugins_cannot_run(data):
    e, _ = await extensions.propose_plugin("local", "0" * 32, "weather", "Gets weather", "http", SCHEMA,
                                           "https://example.com/{city}", '{"city": "x"}')
    for status in ("draft", "disabled"):
        db.run("UPDATE extensions SET status=%s WHERE id=%s", status, e["id"])
        result, _ = await tools.execute(agent.Context("0" * 32, user_id="local"), "plugin_weather", {"city": "x"})
        assert "not enabled" in result["error"]


@pytest.mark.parametrize("url", [
    "http://example.com/{city}", "https://{city}/x", "https://{city}.example.com/", "https://u:p@example.com/{city}",
    "https://example.com:8443/{city}", "https://example.com/{other}", "file:///etc/{city}"])
async def test_bad_http_plugins(data, url):
    with pytest.raises(ValueError):
        await extensions.propose_plugin("local", "0" * 32, "bad_one", "Bad plugin", "http", SCHEMA, url, '{"city": "x"}')


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
                                "::1", "::ffff:127.0.0.1", "fd00::1", "fe80::1", "64:ff9b::7f00:1", "224.0.0.1"])
def test_private_ips_blocked(ip):
    assert not safe_http.is_public(ip)


async def test_http_guard_and_cache(monkeypatch):
    assert safe_http.is_public("8.8.8.8")
    with pytest.raises(safe_http.BlockedURL):
        await safe_http.get("https://localhost/")
    with pytest.raises(safe_http.BlockedURL):
        safe_http.fill("https://a.com/{x}/b", {"x": ".."})
    assert safe_http.fill("https://a.com/{x}", {"x": "a/b?c"}) == "https://a.com/a%2Fb%3Fc"
    hits = []

    async def fetch(url):
        hits.append(url)
        return {"status": 200 if "ok" in url else 500, "body": ""}
    monkeypatch.setattr(safe_http, "_fetch", fetch)
    for path in ("ok", "ok", "bad", "bad"):
        await safe_http.get("https://cache.test/" + path)
    assert len(hits) == 3  # success cached, failure not


def test_request_guards(client):
    assert client.post("/api/conversations", headers={"X-Agent-UI": ""}).status_code == 403
    assert client.get("/api/conversations", headers={"Host": "evil.com"}).status_code == 400
    assert "script-src 'self'" in client.get("/").headers["content-security-policy"]


def test_files(client):
    cid = new(client)
    url = f"/api/conversations/{cid}/files"
    r = client.post(url, files={"file": ("../../evil.html", b"<script>")})
    assert r.json()["name"] == "evil.html"
    assert client.post(url, files={"file": ("evil.html", b"2")}).json()["name"] == "evil_2.html"
    got = client.get(url + "/evil.html")
    assert got.headers["content-disposition"].startswith("attachment") and "sandbox" in got.headers["content-security-policy"]
    assert client.post(url, files={"file": ("a.bin", b"0" * (config.MAX_UPLOAD + 1))}).status_code == 413
    assert files.safe_name("報告 1.pdf") == "報告 1.pdf"
    for bad in ("..", "/", ""):
        with pytest.raises(ValueError):
            files.safe_name(bad)
    client.delete(f"/api/conversations/{cid}")
    assert not files.folder(cid).exists()


def test_attachment_is_expanded_from_disk(client, monkeypatch):
    seen = script(monkeypatch, [chunk(T.Part(text="x"))])
    cid = new(client)
    client.post(f"/api/conversations/{cid}/files", files={"file": ("a.png", b"PNGDATA")})
    chat(client, cid, "see", attachments=["a.png"])
    assert seen[0]["contents"][0].parts[-1].inline_data.data == b"PNGDATA"
    assert "file_ref" in json.dumps(db.get_messages(cid)[0]["content"])
