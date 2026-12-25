"""Login, sessions, and the wall between users."""
import json
import re

import httpx
import pytest
from fake_idp import IdP, serve
from fastapi.testclient import TestClient
from google.genai import types as T
from joserfc.jwk import RSAKey
from test_app import chat, chunk, script

from app import auth, config, db, main

ANN = {"sub": "1", "email": "ann@corp.example", "email_verified": True, "hd": "corp.example", "name": "Ann"}
BOB = {**ANN, "sub": "2", "email": "bob@corp.example", "name": "Bob"}


@pytest.fixture(scope="module")
def idp_server():
    idp = IdP()
    with serve(idp.app, idp.port):
        yield idp


@pytest.fixture
def idp(idp_server, monkeypatch):
    idp_server.user, idp_server.override, idp_server.signer = dict(ANN), {}, idp_server.key
    for key, value in {"SECRET_KEY": "k" * 64, "PUBLIC_URL": "http://localhost", "GOOGLE_CLIENT_ID": "g-id",
                       "GOOGLE_CLIENT_SECRET": "g-secret", "GOOGLE_ALLOWED_DOMAINS": {"corp.example"},
                       "GOOGLE_ALLOWED_EMAILS": {"me@gmail.com"}, "MICROSOFT_CLIENT_ID": "m-id",
                       "MICROSOFT_CLIENT_SECRET": "m-secret", "MICROSOFT_TENANT_ID": "11111111-2222-3333-4444-555555555555"}.items():
        monkeypatch.setattr(config, key, value)
    url = idp_server.url + "/.well-known/openid-configuration"
    monkeypatch.setattr(config, "GOOGLE_METADATA_URL", url)
    monkeypatch.setattr(config, "MICROSOFT_METADATA_URL", url)
    return idp_server


@pytest.fixture
def app(data, idp):
    db.close()  # the app opens its own pool
    with TestClient(main.app, base_url="http://localhost", headers={"X-Agent-UI": "1"}):
        yield


def browser():
    return TestClient(main.app, base_url="http://localhost", headers={"X-Agent-UI": "1"})


def start(client, provider="google", **params):
    r = client.get(f"/auth/{provider}/login", params=params, follow_redirects=False)
    assert r.status_code == 302, r.text
    return httpx.get(r.headers["location"], follow_redirects=False).headers["location"]


def login(client, provider="google", **params):
    return client.get(start(client, provider, **params), follow_redirects=False)


def signed_in(idp, person):
    idp.user = person
    client = browser()
    assert login(client).headers["location"] == "/#welcome"
    return client


def test_login_session_and_logout(app, idp):
    c = browser()
    assert c.get("/api/me").status_code == 401 and len(c.get("/api/login-options").json()["providers"]) == 2
    r = login(c)
    cookie = next(h for h in r.headers.get_list("set-cookie") if h.startswith("session="))
    assert r.headers["location"] == "/#welcome" and "HttpOnly" in cookie and "samesite=lax" in cookie.lower()
    assert c.get("/api/me").json()["name"] == "Ann"
    assert c.cookies["session"] not in json.dumps(db.rows("SELECT * FROM sessions"), default=str)
    old = c.cookies["session"]
    c.post("/api/logout")
    assert browser().get("/api/me", cookies={"session": old}).status_code == 401


def test_sessions_expire(app, idp):
    c = signed_in(idp, ANN)
    db.run("UPDATE sessions SET expires=now() - interval '1 second'")
    assert c.get("/api/me").status_code == 401


def test_first_login_takes_over_the_local_data(app, idp):
    old = db.create_conversation("local", "before login")["id"]
    ann, bob = signed_in(idp, ANN), signed_in(idp, BOB)
    assert [x["id"] for x in ann.get("/api/conversations").json()] == [old]
    assert bob.get("/api/conversations").json() == []
    assert signed_in(idp, ANN).get("/api/conversations").json()  # the same person comes back to the same data


@pytest.mark.parametrize(("claims", "allowed"), [
    ({**ANN, "hd": "evil.example"}, False),
    ({**ANN, "hd": None}, False),  # the address alone proves nothing about the organization
    ({"sub": "9", "email": "me@gmail.com", "email_verified": True}, True),
    ({"sub": "9", "email": "me@gmail.com", "email_verified": False}, False),
    ({"sub": "9", "email": "other@gmail.com", "email_verified": True}, False)])
def test_only_allowed_google_accounts(app, idp, claims, allowed):
    idp.user = claims
    c = browser()
    assert login(c).headers["location"] == ("/#welcome" if allowed else "/login.html#not_allowed")
    assert c.get("/api/me").status_code == (200 if allowed else 401)


@pytest.mark.parametrize("override", [{"aud": "someone-else"}, {"iss": "https://evil.example"}, {"nonce": "old"},
                                      {"exp": 1}, {"no_id_token": True}, "wrong key"])
def test_forged_tokens_are_refused(app, idp, override):
    if override == "wrong key":
        idp.signer = RSAKey.generate_key(2048, {"kid": "k1"})
    else:
        idp.override = override
    c = browser()
    assert login(c).headers["location"] == "/login.html#failed"
    assert c.get("/api/me").status_code == 401 and not db.rows("SELECT * FROM identities")


def test_callback_must_come_from_the_same_browser(app, idp):
    victim, attacker = browser(), browser()
    url = start(attacker)
    assert victim.get(url, follow_redirects=False).headers["location"] == "/login.html#failed"
    assert attacker.get(url, follow_redirects=False).headers["location"] == "/#welcome"
    assert attacker.get(url, follow_redirects=False).headers["location"] == "/login.html#failed"  # only once


def test_link_second_provider(app, idp, monkeypatch):
    ann = signed_in(idp, ANN)
    bob = signed_in(idp, BOB)
    idp.user = {"sub": "ms-1", "email": "ann@corp.example"}
    assert login(ann, "microsoft", link=True).headers["location"] == "/#welcome"
    assert [x["provider"] for x in ann.get("/api/me").json()["linked"]] == ["google", "microsoft"]
    again = browser()
    login(again, "microsoft")
    assert db.one("SELECT count(*) AS n FROM users")["n"] == 2 and again.get("/api/me").json()["name"]
    assert login(bob, "microsoft", link=True).headers["location"] == "/login.html#already_linked"


@pytest.mark.parametrize("change", [
    {"GOOGLE_ALLOWED_DOMAINS": set(), "GOOGLE_ALLOWED_EMAILS": set()}, {"MICROSOFT_TENANT_ID": "common"}, {"MICROSOFT_TENANT_ID": "corp.example"},
    {"MICROSOFT_TENANT_ID": auth.PERSONAL_ACCOUNTS},
    {"MICROSOFT_TENANT_ID": ""}, {"SECRET_KEY": ""}, {"GOOGLE_CLIENT_SECRET": ""},
    {"GOOGLE_CLIENT_ID": "", "MICROSOFT_CLIENT_ID": "", "PUBLIC_URL": "https://agent.corp.example"}])
def test_unsafe_configuration_does_not_start(idp, monkeypatch, change):
    auth.setup()
    for key, value in change.items():
        monkeypatch.setattr(config, key, value)
    with pytest.raises(RuntimeError):
        auth.setup()


# --- the wall between users ----------------------------------------------
def api_routes():
    for route in main.app.routes:
        if getattr(route, "path", "").startswith(("/api/", "/oauth/")):
            for method in route.methods - {"HEAD"}:
                yield method, route.path


def test_every_endpoint_needs_a_login(app):
    c = browser()
    checked = 0
    for method, path in api_routes():
        if path in auth.PUBLIC_API:
            continue
        r = c.request(method, re.sub(r"{\w+}", "1", path), follow_redirects=False)
        assert r.status_code == 401, (method, path)
        checked += 1
    assert checked > 40


BODIES = {"/chat": {"text": "x"}, "/content": {"content": "HACKED"}, "/status": {"status": "enabled"},
          "/enabled": {"enabled": False}, "/policy": {"tools": ["t"], "policy": "allow"}, "/projects/": {"name": "HACKED"},
          "/approvals/": {"decision": "once"}, "/branch": {"message_id": 1}, "/agents/": {"name": "HACKED"}}


def test_nobody_reaches_another_users_data(app, idp, monkeypatch):
    script(monkeypatch, [chunk(T.Part(text="ANNSECRET"))])
    ann, bob = signed_in(idp, ANN), signed_in(idp, BOB)
    pid = ann.post("/api/projects", json={"name": "ANNSECRET", "instructions": "ANNSECRET"}).json()["id"]
    cid = ann.post("/api/conversations", json={"project_id": pid}).json()["id"]
    chat(ann, cid, "ANNSECRET")
    ann.post(f"/api/conversations/{cid}/files", files={"file": ("a.md", b"ANNSECRET")})
    did = ann.post("/api/documents", files={"file": ("ANNSECRET.md", b"text")}).json()["id"]
    ann.put("/api/instructions", json={"text": "ANNSECRET"})
    sid = ann.post("/api/schedules", json={"title": "ANNSECRET", "prompt": "ANNSECRET", "repeat": "daily",
                                           "first_run": "2030-01-01T08:00"}).json()["id"]
    uid = db.one("SELECT user_id FROM conversations")["user_id"]
    mid = db.add_memory(uid, "ANNSECRET")["id"]
    eid = db.add_extension(uid, "skill", "annsecret", "ANNSECRET", {"instructions": "ANNSECRET"})["id"]
    gid = ann.post("/api/agents", json={"name": "ANNSECRET", "instructions": "ANNSECRET"}).json()["id"]
    xid = "a" * 32
    db.run("INSERT INTO connectors (id, user_id, catalog, slug, name, url, auth, access, secret) "
           "VALUES (%s, %s, '', 'x', 'ANNSECRET', 'https://x.example/', 'none', 'write', '')", xid, uid)
    ids = {"cid": cid, "pid": pid, "did": did, "sid": sid, "mid": str(mid), "eid": eid, "xid": xid, "name": "a.md",
           "aid": "1", "gid": gid}

    def everything():
        tables = ("conversations", "messages", "projects", "documents", "schedules", "memories", "extensions", "connectors", "agents")
        return {t: db.rows(f"SELECT * FROM {t} WHERE id IS NOT NULL ORDER BY id") for t in tables}

    before = everything()
    for method, path in api_routes():
        if path.startswith("/oauth/") or path == "/api/logout":
            continue
        url = path
        for key, value in ids.items():
            url = url.replace("{" + key + "}", value)
        body = next((b for end, b in BODIES.items() if end in url), {})
        if "{" in path:  # someone else's object
            send = {"files": {"file": ("b.md", b"x")}} if url.endswith("/files") else {"json": body}
            r = bob.request(method, url, headers={"sec-fetch-dest": "iframe"}, **({} if method in ("GET", "DELETE") else send))
            assert r.status_code == 404 or r.json() in ({"ok": False}, {"ok": True}), (method, path, r.status_code, r.text)
        else:
            r = bob.get(url)
        assert "ANNSECRET" not in r.text, (method, path)
    assert everything() == before
    # and pointing at a foreign project or document set does not help either
    assert bob.post("/api/conversations", json={"project_id": pid}).status_code == 404
    assert bob.post(f"/api/documents?project_id={pid}", files={"file": ("b.md", b"x")}).status_code == 404
    assert bob.get(f"/api/documents?project_id={pid}").json() == []
    assert bob.post("/api/conversations", json={"agent_id": gid}).status_code == 404
    assert bob.post(f"/api/documents?agent_id={gid}", files={"file": ("b.md", b"x")}).status_code == 404


def test_the_model_sees_only_its_own_user(app, idp, monkeypatch):
    seen = script(monkeypatch, [chunk(T.Part(text="x"))])
    ann, bob = signed_in(idp, ANN), signed_in(idp, BOB)
    uid = db.one("SELECT user_id FROM identities WHERE subject='1'")["user_id"]
    db.add_memory(uid, "ANNSECRET")
    db.add_extension(uid, "skill", "ann_skill", "ANNSECRET", {"instructions": "x"}, "enabled")
    db.run("INSERT INTO documents (id, user_id, name, sha256, bytes, status, embedding_model) "
           "VALUES ('d', %s, 'ANNSECRET.pdf', 'h', 1, 'ready', 'm')", uid)
    for c in (ann, bob):
        chat(c, c.post("/api/conversations").json()["id"])
    assert seen[0]["system"].count("ANNSECRET") == 3 and "ANNSECRET" not in seen[1]["system"]
