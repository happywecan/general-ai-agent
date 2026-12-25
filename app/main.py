import asyncio
import json
import logging
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from typing import Literal
from urllib.parse import quote

import httpx2
from authlib.integrations.starlette_client import OAuthError as LoginError
from fastapi import FastAPI, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from mcp.client.oauth import OAuthError
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import (
    approvals,
    auth,
    config,
    connectors,
    custom_agents,
    db,
    files,
    import_sqlite,
    knowledge,
    sandbox,
    scheduler,
    schedules,
    shares,
    telemetry,
    tools,
    turns,
)
from .auth import Me
from .turns import running

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_):
    auth.setup()
    db.init()
    config.FILES_DIR.mkdir(parents=True, exist_ok=True)
    import_sqlite.run()
    turns.resume_all()
    workers = [asyncio.create_task(knowledge.worker()), asyncio.create_task(scheduler.worker())]
    log.info("started", extra={"version": config.VERSION})
    yield
    for task in workers:
        task.cancel()
    await asyncio.gather(*workers, return_exceptions=True)
    await turns.suspend_all()
    db.close()


app = FastAPI(title="General AI Agent", lifespan=lifespan)

CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; connect-src 'self'; frame-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


@app.middleware("http")
async def guard(request: Request, call_next):
    # A custom header forces a CORS preflight, which we never grant: other sites cannot make
    # the browser send state-changing requests to this local server (CSRF).
    if request.method not in ("GET", "HEAD") and request.headers.get("x-agent-ui") != "1":
        return JSONResponse({"detail": "missing X-Agent-UI header"}, 403)
    path = request.url.path
    if path.startswith(("/api/", "/oauth/")) and path not in auth.PUBLIC_API:  # closed by default for new endpoints
        request.state.user_id = await run_in_threadpool(auth.user_of, request)
        if not request.state.user_id:
            return JSONResponse({"detail": "請先登入"}, 401)
    start = time.monotonic()
    response = await call_next(request)
    route = getattr(request.scope.get("route"), "path", "")
    if route and route != "/api/health":
        # The route template, not the URL: OAuth callbacks carry codes in their query string.
        log.log(logging.ERROR if response.status_code >= 500 else logging.INFO, "http_request", extra={
            "method": request.method, "route": route, "status": response.status_code,
            "duration_ms": round((time.monotonic() - start) * 1000)})
    response.headers.setdefault("Content-Security-Policy", CSP)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers.setdefault("Cache-Control", "no-cache")
    return response


telemetry.setup("web", app)

# TrustedHost is outermost: rejects foreign Host headers (DNS rebinding).
# Holds state, nonce and PKCE verifier between leaving for the provider and coming back.
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY or secrets.token_hex(32), session_cookie="login",
                   max_age=600, same_site="lax", https_only=config.PUBLIC_URL.startswith("https://"))
app.add_middleware(TrustedHostMiddleware, allowed_hosts=config.ALLOWED_HOSTS)


class ChatIn(BaseModel):
    text: str = Field("", max_length=50_000)
    model: str = config.DEFAULT_MODEL
    level: str = "low"
    research: bool = False
    replace: int | None = None     # id of the user message this one is a new version of
    regenerate: int | None = None  # id of the user message to answer again
    attachments: list[str] = Field(default_factory=list, max_length=10)
    connectors: list[str] = Field(default_factory=list, max_length=50)


class ConnectorIn(BaseModel):
    catalog: str = ""
    auth: Literal["none", "token", "oauth", "oauth_auto"]
    access: Literal["read", "write"] = "read"
    name: str = Field("", max_length=100)
    url: str = Field("", max_length=500)
    token: str = Field("", max_length=4000)
    client_id: str = Field("", max_length=500)
    client_secret: str = Field("", max_length=500)


class PolicyIn(BaseModel):
    tools: list[str] = Field(min_length=1, max_length=200)
    policy: Literal["allow", "ask", "block"]


class DecisionIn(BaseModel):
    decision: Literal["once", "always", "deny"]
    content: dict = Field(default_factory=dict)


class NewConversationIn(BaseModel):
    project_id: str | None = None
    agent_id: str | None = None


class BranchIn(BaseModel):
    message_id: int


class ConversationPatch(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=100)
    project_id: str | None = None  # null moves it out of its project


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    instructions: str = Field("", max_length=8000)


class AgentIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    description: str = Field("", max_length=300)
    instructions: str = Field("", max_length=20_000)
    model: str = config.DEFAULT_MODEL
    level: str = "low"
    tools: list[str] = Field(default_factory=lambda: list(tools.GROUPS), max_length=20)
    connectors: list[str] = Field(default_factory=list, max_length=50)


class InstructionsIn(BaseModel):
    text: str = Field("", max_length=8000)


class ScheduleIn(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    prompt: str = Field(min_length=2, max_length=5000)
    first_run: str = Field(max_length=40)
    repeat: Literal["once", "daily", "weekdays", "weekly", "monthly"]
    model: str = config.DEFAULT_MODEL
    level: str = "low"
    connectors: list[str] = Field(default_factory=list, max_length=50)


class EnabledIn(BaseModel):
    enabled: bool


class ContentIn(BaseModel):
    content: str = Field(max_length=2_000_000)


class StatusIn(BaseModel):
    status: Literal["enabled", "disabled"]


def conversation(uid, cid):
    """404 for someone else's conversation too, so that ids cannot be probed."""
    found = db.get_conversation(cid)
    if not found or found["user_id"] != uid:
        raise HTTPException(404, "conversation not found")
    return found


@app.get("/api/health")
def health():
    db.one("SELECT 1")
    return {"ok": True, "version": config.VERSION}


# --- login ---------------------------------------------------------------
@app.get("/api/login-options")
def login_options():
    return {"providers": [{"id": k, "label": p["label"]} for k, p in auth.providers().items()]}


@app.get("/auth/{provider}/login")
async def login(provider: str, request: Request, link: bool = False):
    if str(request.base_url).rstrip("/") != config.PUBLIC_URL:
        return RedirectResponse(config.PUBLIC_URL + "/login.html", 303)  # the cookie must match the callback host
    try:
        client = auth.client(provider)
    except auth.LoginRefused:
        raise HTTPException(404) from None
    request.session.clear()
    if link and (uid := await run_in_threadpool(auth.user_of, request)):
        request.session["link_to"] = uid
    try:
        return await client.authorize_redirect(request, auth.redirect_uri(provider), prompt="select_account")
    except (LoginError, httpx2.HTTPError):  # provider unreachable, or its settings are wrong
        log.exception("login_unavailable", extra={"provider": provider})
        return RedirectResponse("/login.html#unavailable", 303)


@app.get("/auth/{provider}/callback")
async def login_callback(provider: str, request: Request):
    link_to = request.session.get("link_to")
    if link_to and link_to != await run_in_threadpool(auth.user_of, request):
        link_to = None  # signed out in the meantime
    try:
        claims = await auth.finish(provider, request)
        uid = await run_in_threadpool(auth.user_for, provider, claims, link_to)
    except (auth.LoginRefused, LoginError, httpx2.HTTPError) as e:
        reason = str(e) if isinstance(e, auth.LoginRefused) else "failed"
        log.warning("login_failed", extra={"provider": provider, "reason": reason, "error_type": type(e).__name__})
        return RedirectResponse(f"/login.html#{reason}", 303)
    finally:
        request.session.clear()
    log.info("login_ok", extra={"provider": provider, "user_id": uid})
    response = RedirectResponse("/#welcome", 303)
    response.set_cookie(auth.cookie_name(), auth.open_session(uid), max_age=auth.SESSION_DAYS * 86400, httponly=True,
                        samesite="lax", secure=config.PUBLIC_URL.startswith("https://"), path="/")
    return response


@app.post("/api/logout")
def logout(uid: Me, request: Request, response: Response):
    auth.close_session(request)
    response.delete_cookie(auth.cookie_name(), path="/", httponly=True, samesite="lax",
                           secure=config.PUBLIC_URL.startswith("https://"))
    return {"ok": True}


@app.get("/api/me")
def me(uid: Me):
    user = db.one("SELECT name, email FROM users WHERE id=%s", uid)
    linked = db.rows("SELECT provider, email FROM identities WHERE user_id=%s ORDER BY created", uid)
    return {**user, "login": auth.enabled(), "linked": linked, **login_options()}


@app.get("/api/config")
async def get_config(uid: Me):
    return {"models": config.MODELS, "default_model": config.DEFAULT_MODEL,
            "tool_groups": list(tools.GROUPS), "has_key": bool(config.GEMINI_API_KEY), "grafana": config.GRAFANA_URL if uid == auth.LOCAL else "",  # shows everyone's activity
             "sandbox": await sandbox.available()}


@app.get("/api/conversations")
def conversations(uid: Me):
    return db.rows("SELECT * FROM conversations WHERE user_id=%s ORDER BY updated DESC LIMIT 200", uid)


@app.post("/api/conversations")
def new_conversation(uid: Me, body: NewConversationIn | None = None):
    pid = body.project_id if body else None
    if pid:
        project(uid, pid)
    if body and body.agent_id:
        custom_agent(uid, body.agent_id)
    return db.create_conversation(uid, project_id=pid, agent_id=body and body.agent_id)


@app.get("/api/conversations/{cid}")
async def read_conversation(uid: Me, cid: str):
    conv, path, versions, run = conversation(uid, cid), db.get_messages(cid), db.branches(cid), running.get(cid)
    summarized = next((m for m in reversed(path) if m["summary"]), None)
    return {**conv, "running": run is not None, "approvals": approvals.waiting(cid),
            "stream": run and {"run": run.id, "after": run.base},  # what is not in the messages below
            "summary": summarized["summary"] if summarized else "", "summary_until": summarized["id"] if summarized else 0,
            "messages": [{"id": m["id"], "role": m["role"], "versions": versions.get(m["id"], []), **m["ui"]} for m in path]}


@app.patch("/api/conversations/{cid}")
def update_conversation(uid: Me, cid: str, body: ConversationPatch):
    conversation(uid, cid)
    if body.title:
        db.run("UPDATE conversations SET title=%s WHERE id=%s", body.title, cid)
    if "project_id" in body.model_fields_set:
        if body.project_id:
            project(uid, body.project_id)
        db.run("UPDATE conversations SET project_id=%s WHERE id=%s", body.project_id, cid)
    return conversation(uid, cid)


@app.delete("/api/conversations/{cid}")
async def delete_conversation(uid: Me, cid: str):
    conversation(uid, cid)
    await turns.stop(cid)
    db.run("DELETE FROM conversations WHERE id=%s", cid)
    files.delete_all(cid)
    return {"ok": True}


@app.post("/api/conversations/{cid}/stop")
async def stop(uid: Me, cid: str):
    conversation(uid, cid)
    await turns.stop(cid)
    return {"ok": True}


@app.post("/api/conversations/{cid}/files")
async def upload(uid: Me, cid: str, file: UploadFile):
    conversation(uid, cid)
    data = await file.read(config.MAX_UPLOAD + 1)
    if len(data) > config.MAX_UPLOAD:
        raise HTTPException(413, "檔案上限 8 MB")
    try:
        name = files.safe_name(file.filename or "file")
        stem, dot, ext = name.rpartition(".")
        n = 1
        while files.path_of(cid, name).exists():
            n += 1
            name = f"{stem}_{n}.{ext}" if dot else f"{ext}_{n}"
        return {"name": files.save(cid, name, data)}
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@app.get("/api/conversations/{cid}/files/{name}")
def download(uid: Me, cid: str, name: str):
    conversation(uid, cid)
    try:
        path = files.path_of(cid, name)
    except ValueError:
        raise HTTPException(404) from None
    if not path.is_file():
        raise HTTPException(404, "file not found")
    # Only bitmap images are shown inline. HTML/SVG could run scripts on our origin.
    mime = files.INLINE_IMAGES.get(path.suffix.lower())
    return FileResponse(path, media_type=mime or "application/octet-stream", filename=path.name,
                        content_disposition_type="inline" if mime else "attachment",
                        headers={"Content-Security-Policy": "default-src 'none'; sandbox"})


@app.post("/api/conversations/{cid}/chat")
async def chat(uid: Me, cid: str, body: ChatIn):
    conversation(uid, cid)
    try:
        message_id, run = turns.start(
            cid, body.text.strip(), body.attachments, model=body.model, level=body.level, connectors=body.connectors,
            research=body.research, replace=body.replace, regenerate=body.regenerate)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    except turns.Busy:
        raise HTTPException(409, "這個對話還在回覆中") from None

    return StreamingResponse(sse(run), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Message-Id": str(message_id)})


async def sse(run, after=0):
    async for event in run.follow(after):
        yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
    if not run.suspended:  # without 'done' the page knows that it should reconnect
        yield 'data: {"type": "done"}\n\n'


@app.get("/api/conversations/{cid}/stream")
async def join(uid: Me, cid: str, run: str = "", after: int = 0):
    """Joins a running turn: first what was missed, then live."""
    conversation(uid, cid)
    found = running.get(cid)
    if not found or found.id != run:
        raise HTTPException(409, "this turn has ended")
    return StreamingResponse(sse(found, max(0, after)), media_type="text/event-stream", headers={"Cache-Control": "no-store"})


@app.post("/api/conversations/{cid}/branch")
async def branch(uid: Me, cid: str, body: BranchIn):
    conversation(uid, cid)
    if cid in running:
        raise HTTPException(409, "這個對話還在回覆中")
    if not db.show_branch(cid, body.message_id):
        raise HTTPException(404, "message not found")
    return {"ok": True}


@app.post("/api/conversations/{cid}/approvals/{aid}")
async def decide(uid: Me, cid: str, aid: str, body: DecisionIn):
    conversation(uid, cid)
    if not approvals.answer(cid, aid, body.model_dump()):
        raise HTTPException(404, "這個請求已經處理過或過期")
    return {"ok": True}


def existing_file(uid, cid, name):
    conversation(uid, cid)
    try:
        path = files.path_of(cid, name)
    except ValueError:
        raise HTTPException(404) from None
    if not path.is_file():
        raise HTTPException(404, "file not found")
    return path


# The page was written by a model, so it is untrusted code: an opaque origin (no cookies, no API) and no
# network. Our own frame-src keeps it from navigating elsewhere, so it must never open as a full page.
PREVIEW_CSP = ("sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
               "img-src data: blob:; font-src data:; media-src data: blob:; form-action 'none'; base-uri 'none'; "
               "frame-ancestors 'self'")


@app.get("/api/conversations/{cid}/files/{name}/preview")
def preview(uid: Me, cid: str, name: str, request: Request):
    path = existing_file(uid, cid, name)
    if path.suffix.lower() not in (".html", ".svg") or request.headers.get("sec-fetch-dest") != "iframe":
        raise HTTPException(403, "only available inside the preview panel")
    return Response(path.read_bytes(), media_type="text/html; charset=utf-8",
                    headers={"Content-Security-Policy": PREVIEW_CSP, "Cache-Control": "no-store"})


@app.get("/api/conversations/{cid}/files/{name}/content")
def file_content(uid: Me, cid: str, name: str):
    return {"content": existing_file(uid, cid, name).read_text(errors="replace")[:2_000_000]}


@app.put("/api/conversations/{cid}/files/{name}/content")
def save_content(uid: Me, cid: str, name: str, body: ContentIn):
    path = existing_file(uid, cid, name)
    if path.suffix.lower() not in tools.DOCUMENT_TYPES:
        raise HTTPException(400, "this file cannot be edited as text")
    try:
        return {"name": files.save(cid, name, body.content.encode())}
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


# --- share and export ----------------------------------------------------
@app.get("/api/conversations/{cid}/share")
def share_status(uid: Me, cid: str):
    conversation(uid, cid)
    return {"share": shares.get(cid), "local_only": config.PUBLIC_URL.startswith("http://localhost")}


@app.post("/api/conversations/{cid}/share")
def share(uid: Me, cid: str):
    conversation(uid, cid)
    return shares.save(cid)


@app.delete("/api/conversations/{cid}/share")
def unshare(uid: Me, cid: str):
    conversation(uid, cid)
    return {"ok": db.run("DELETE FROM shares WHERE conversation_id=%s", cid) > 0}


@app.get("/api/shared")
def shared(x_share_token: str = Header("")):
    # The token travels in the URL fragment and this header, so it never reaches logs or traces.
    found = db.one("SELECT snapshot, updated FROM shares WHERE token=%s", x_share_token)
    if not found:
        raise HTTPException(404, "這個分享連結不存在或已取消")
    return {**found["snapshot"], "updated": found["updated"]}


@app.get("/api/conversations/{cid}/export")
def export(uid: Me, cid: str):
    name = quote(files.safe_name(conversation(uid, cid)["title"].replace(".", "_")) + ".md")
    return Response(shares.markdown(cid), media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{name}"})


# --- projects ------------------------------------------------------------
def project(uid, pid):
    if not (found := db.get_project(uid, pid)):
        raise HTTPException(404, "project not found")
    return found


@app.get("/api/projects")
def projects(uid: Me):
    return db.rows("SELECT * FROM projects WHERE user_id=%s ORDER BY created, id", uid)


@app.post("/api/projects")
def new_project(uid: Me, body: ProjectIn):
    return db.one("INSERT INTO projects (id, user_id, name, instructions) VALUES (%s, %s, %s, %s) RETURNING *",
                  uuid.uuid4().hex, uid, body.name, body.instructions)


@app.put("/api/projects/{pid}")
def update_project(uid: Me, pid: str, body: ProjectIn):
    project(uid, pid)
    return db.one("UPDATE projects SET name=%s, instructions=%s WHERE id=%s RETURNING *", body.name, body.instructions, pid)


@app.delete("/api/projects/{pid}")
def delete_project(uid: Me, pid: str):
    """Its documents go too; its conversations stay, outside any project."""
    project(uid, pid)
    for d in knowledge.list_documents(uid, pid):
        knowledge.delete(uid, d["id"])
    return {"ok": db.run("DELETE FROM projects WHERE id=%s", pid) > 0}


# --- agents --------------------------------------------------------------
def custom_agent(uid, gid):
    if not (found := custom_agents.get(uid, gid)):
        raise HTTPException(404, "agent not found")
    return found


@app.get("/api/agents")
def list_agents(uid: Me):
    return custom_agents.rows(uid)


@app.post("/api/agents")
def new_agent(uid: Me, body: AgentIn):
    try:
        return custom_agents.create(uid, body.model_dump())
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@app.put("/api/agents/{gid}")
def update_agent(uid: Me, gid: str, body: AgentIn):
    custom_agent(uid, gid)
    try:
        return custom_agents.update(uid, gid, body.model_dump())
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@app.delete("/api/agents/{gid}")
def delete_agent(uid: Me, gid: str):
    """Its documents go too; its conversations stay and continue with the normal assistant."""
    custom_agent(uid, gid)
    for d in knowledge.list_documents(uid, agent_id=gid):
        knowledge.delete(uid, d["id"])
    return {"ok": db.run("DELETE FROM agents WHERE id=%s AND user_id=%s", gid, uid) > 0}


# --- schedules -----------------------------------------------------------
@app.get("/api/schedules")
def list_schedules(uid: Me):
    return schedules.rows(uid)


@app.post("/api/schedules")
def new_schedule(uid: Me, body: ScheduleIn):
    if body.model not in config.MODELS or body.level not in config.MODELS[body.model]["levels"]:
        raise HTTPException(400, "unknown model or thinking level")
    try:
        ready = schedules.prepare(uid, body.title, body.prompt, body.first_run, body.repeat)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return schedules.create(uid, ready, body.model, body.level, body.connectors)


@app.post("/api/schedules/{sid}/enabled")
def enable_schedule(uid: Me, sid: str, body: EnabledIn):
    try:
        return {"ok": schedules.set_enabled(uid, sid, body.enabled)}
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@app.post("/api/schedules/{sid}/run")
async def run_schedule(uid: Me, sid: str):
    row = db.one("SELECT * FROM schedules WHERE id=%s AND user_id=%s", sid, uid)
    if not row:
        raise HTTPException(404, "schedule not found")
    try:
        return {"conversation_id": scheduler.launch(row)}
    except turns.Busy:
        raise HTTPException(409, "這個排程正在執行") from None


@app.delete("/api/schedules/{sid}")
def delete_schedule(uid: Me, sid: str):
    return {"ok": db.run("DELETE FROM schedules WHERE id=%s AND user_id=%s", sid, uid) > 0}


# --- connectors ----------------------------------------------------------
@app.exception_handler(connectors.ConnectorError)
async def connector_error(_, e):
    return JSONResponse({"detail": str(e)}, 400)


def connector(uid, xid):
    row = connectors.get(xid)
    if not row or row["user_id"] != uid:
        raise HTTPException(404, "connector not found")
    return row


@app.get("/api/connectors")
async def list_connectors(uid: Me):
    shown = ("name", "icon", "url", "description", "publisher", "auth", "access", "token_url", "token_help",
             "oauth_url", "oauth_help")
    return {"ready": bool(config.SECRET_KEY),
            "catalog": [{"id": k, "shared": connectors.shared_client(k) is not None, **{f: e[f] for f in shown if f in e},
                         **({"redirect_uri": connectors.redirect_uri(e["issuer"])} if "issuer" in e else {})}
                        for k, e in connectors.CATALOG.items()],
            "connected": [await connectors.public_view(r) for r in connectors.rows(uid)]}


@app.post("/api/connectors")
async def add_connector(uid: Me, body: ConnectorIn):
    return await connectors.public_view(await connectors.create(uid, **body.model_dump()))


@app.post("/api/connectors/{xid}/authorize")
async def authorize_connector(uid: Me, xid: str, request: Request, response: Response):
    if str(request.base_url).rstrip("/") != config.PUBLIC_URL:
        raise HTTPException(400, f"請改用 {config.PUBLIC_URL} 開啟本站再連接")  # the cookie must match the callback host
    session = request.cookies.get("agent_session") or secrets.token_urlsafe(32)
    url = await connectors.authorize(connector(uid, xid), session)
    # Lax: the cookie must survive the top-level redirect back from the provider.
    response.set_cookie("agent_session", session, httponly=True, samesite="lax", max_age=3600,
                        secure=config.PUBLIC_URL.startswith("https://"))
    return {"url": url}


@app.get("/oauth/{issuer}/callback")
async def oauth_callback(uid: Me, issuer: str, request: Request):
    try:
        await connectors.finish(uid, str(request.url), request.cookies.get("agent_session", ""))
        outcome = "ok"
    except (OAuthError, ValueError):  # ValueError: no session cookie, or the tools could not be listed
        outcome = "failed"
    return RedirectResponse(f"/#connected={outcome}", 303)


@app.post("/api/connectors/{xid}/refresh")
async def refresh_connector(uid: Me, xid: str):
    return await connectors.public_view(await connectors.refresh(connector(uid, xid)))


@app.post("/api/connectors/{xid}/policy")
async def connector_policy(uid: Me, xid: str, body: PolicyIn):
    connectors.set_policy(connector(uid, xid), body.tools, body.policy)
    return await connectors.public_view(connector(uid, xid))


@app.delete("/api/connectors/{xid}")
async def delete_connector(uid: Me, xid: str):
    await connectors.remove(connector(uid, xid))
    return {"ok": True}


@app.get("/api/instructions")
def get_instructions(uid: Me):
    return {"text": db.one("SELECT instructions FROM users WHERE id=%s", uid)["instructions"]}


@app.put("/api/instructions")
def set_instructions(uid: Me, body: InstructionsIn):
    db.run("UPDATE users SET instructions=%s WHERE id=%s", body.text.strip(), uid)
    return get_instructions(uid)


@app.get("/api/memories")
def memories(uid: Me):
    return db.list_memories(uid)


@app.delete("/api/memories/{mid}")
def delete_memory(uid: Me, mid: int):
    return {"ok": db.run("DELETE FROM memories WHERE id=%s AND user_id=%s", mid, uid) > 0}


# --- knowledge base ------------------------------------------------------
@app.get("/api/documents")
def documents(uid: Me, project_id: str | None = None, agent_id: str | None = None):
    return knowledge.list_documents(uid, project_id, agent_id)


@app.post("/api/documents")
async def add_document(uid: Me, file: UploadFile, project_id: str | None = None, agent_id: str | None = None):
    if agent_id:
        custom_agent(uid, agent_id)
    if project_id:
        project(uid, project_id)
    data = await file.read(config.MAX_UPLOAD + 1)
    if len(data) > config.MAX_UPLOAD:
        raise HTTPException(413, "檔案上限 8 MB")
    try:
        return knowledge.add(uid, file.filename or "file", data, project_id, agent_id)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@app.post("/api/documents/{did}/retry")
async def retry_document(uid: Me, did: str):
    knowledge.retry(uid, did)
    return {"ok": True}


@app.delete("/api/documents/{did}")
def delete_document(uid: Me, did: str):
    return {"ok": knowledge.delete(uid, did)}


@app.get("/api/extensions")
def list_extensions(uid: Me):
    return db.list_extensions(uid)


@app.post("/api/extensions/{eid}/status")
def set_status(uid: Me, eid: str, body: StatusIn):
    found = db.one("UPDATE extensions SET status=%s WHERE id=%s AND user_id=%s RETURNING *", body.status, eid, uid)
    if not found:
        raise HTTPException(404)
    return found


@app.delete("/api/extensions/{eid}")
def delete_extension(uid: Me, eid: str):
    return {"ok": db.run("DELETE FROM extensions WHERE id=%s AND user_id=%s", eid, uid) > 0}


app.mount("/", StaticFiles(directory=config.ROOT / "static", html=True), name="static")
