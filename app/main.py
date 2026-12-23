import asyncio
import json
import logging
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from typing import Literal
from urllib.parse import quote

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
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import (
    approvals,
    config,
    connectors,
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
from .turns import running

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_):
    db.init()
    config.FILES_DIR.mkdir(parents=True, exist_ok=True)
    import_sqlite.run()
    workers = [asyncio.create_task(knowledge.worker()), asyncio.create_task(scheduler.worker())]
    log.info("started", extra={"version": config.VERSION})
    yield
    for task in workers:
        task.cancel()
    await asyncio.gather(*workers, return_exceptions=True)
    await turns.stop_all()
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

# Outermost: rejects foreign Host headers (DNS rebinding).
app.add_middleware(TrustedHostMiddleware, allowed_hosts=config.ALLOWED_HOSTS)


class ChatIn(BaseModel):
    text: str = Field("", max_length=50_000)
    model: str = config.DEFAULT_MODEL
    level: str = "low"
    research: bool = False
    replace: int | None = None  # id of the user message this one replaces (edit, regenerate)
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


class ConversationPatch(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=100)
    project_id: str | None = None  # null moves it out of its project


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    instructions: str = Field("", max_length=8000)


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


def conversation(cid):
    found = db.get_conversation(cid)
    if not found:
        raise HTTPException(404, "conversation not found")
    return found


@app.get("/api/health")
def health():
    db.one("SELECT 1")
    return {"ok": True, "version": config.VERSION}


@app.get("/api/config")
async def get_config():
    return {"models": config.MODELS, "default_model": config.DEFAULT_MODEL,
            "has_key": bool(config.GEMINI_API_KEY), "grafana": config.GRAFANA_URL, "sandbox": await sandbox.available()}


@app.get("/api/conversations")
def conversations():
    return db.rows("SELECT * FROM conversations ORDER BY updated DESC LIMIT 200")


@app.post("/api/conversations")
def new_conversation(body: NewConversationIn | None = None):
    pid = body.project_id if body else None
    if pid:
        project(pid)
    return db.create_conversation(project_id=pid)


@app.get("/api/conversations/{cid}")
def read_conversation(cid: str):
    return {**conversation(cid), "running": cid in running, "approvals": approvals.waiting(cid),
            "messages": [{"id": m["id"], "role": m["role"], **m["ui"]} for m in db.get_messages(cid)]}


@app.patch("/api/conversations/{cid}")
def update_conversation(cid: str, body: ConversationPatch):
    conversation(cid)
    if body.title:
        db.run("UPDATE conversations SET title=%s WHERE id=%s", body.title, cid)
    if "project_id" in body.model_fields_set:
        if body.project_id:
            project(body.project_id)
        db.run("UPDATE conversations SET project_id=%s WHERE id=%s", body.project_id, cid)
    return conversation(cid)


@app.delete("/api/conversations/{cid}")
async def delete_conversation(cid: str):
    conversation(cid)
    await stop(cid)
    db.run("DELETE FROM conversations WHERE id=%s", cid)
    files.delete_all(cid)
    return {"ok": True}


@app.post("/api/conversations/{cid}/stop")
async def stop(cid: str):
    await turns.stop(cid)
    return {"ok": True}


@app.post("/api/conversations/{cid}/files")
async def upload(cid: str, file: UploadFile):
    conversation(cid)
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
def download(cid: str, name: str):
    conversation(cid)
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
async def chat(cid: str, body: ChatIn):
    conversation(cid)
    try:
        message_id, queue = turns.start(
            cid, body.text.strip(), body.attachments, model=body.model, level=body.level, connectors=body.connectors,
            research=body.research, replace=body.replace)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    except turns.Busy:
        raise HTTPException(409, "這個對話還在回覆中") from None

    async def events():
        while (event := await queue.get()) is not None:
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        yield 'data: {"type": "done"}\n\n'

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Message-Id": str(message_id)})


@app.post("/api/conversations/{cid}/approvals/{aid}")
async def decide(cid: str, aid: str, body: DecisionIn):
    if not approvals.answer(cid, aid, body.model_dump()):
        raise HTTPException(404, "這個請求已經處理過或過期")
    return {"ok": True}


def existing_file(cid, name):
    conversation(cid)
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
def preview(cid: str, name: str, request: Request):
    path = existing_file(cid, name)
    if path.suffix.lower() not in (".html", ".svg") or request.headers.get("sec-fetch-dest") != "iframe":
        raise HTTPException(403, "only available inside the preview panel")
    return Response(path.read_bytes(), media_type="text/html; charset=utf-8",
                    headers={"Content-Security-Policy": PREVIEW_CSP, "Cache-Control": "no-store"})


@app.get("/api/conversations/{cid}/files/{name}/content")
def file_content(cid: str, name: str):
    return {"content": existing_file(cid, name).read_text(errors="replace")[:2_000_000]}


@app.put("/api/conversations/{cid}/files/{name}/content")
def save_content(cid: str, name: str, body: ContentIn):
    path = existing_file(cid, name)
    if path.suffix.lower() not in tools.DOCUMENT_TYPES:
        raise HTTPException(400, "this file cannot be edited as text")
    try:
        return {"name": files.save(cid, name, body.content.encode())}
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


# --- share and export ----------------------------------------------------
@app.get("/api/conversations/{cid}/share")
def share_status(cid: str):
    conversation(cid)
    return {"share": shares.get(cid), "local_only": config.PUBLIC_URL.startswith("http://localhost")}


@app.post("/api/conversations/{cid}/share")
def share(cid: str):
    conversation(cid)
    return shares.save(cid)


@app.delete("/api/conversations/{cid}/share")
def unshare(cid: str):
    return {"ok": db.run("DELETE FROM shares WHERE conversation_id=%s", cid) > 0}


@app.get("/api/shared")
def shared(x_share_token: str = Header("")):
    # The token travels in the URL fragment and this header, so it never reaches logs or traces.
    found = db.one("SELECT snapshot, updated FROM shares WHERE token=%s", x_share_token)
    if not found:
        raise HTTPException(404, "這個分享連結不存在或已取消")
    return {**found["snapshot"], "updated": found["updated"]}


@app.get("/api/conversations/{cid}/export")
def export(cid: str):
    name = quote(files.safe_name(conversation(cid)["title"].replace(".", "_")) + ".md")
    return Response(shares.markdown(cid), media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{name}"})


# --- projects ------------------------------------------------------------
def project(pid):
    if not (found := db.get_project(pid)):
        raise HTTPException(404, "project not found")
    return found


@app.get("/api/projects")
def projects():
    return db.rows("SELECT * FROM projects ORDER BY created, id")


@app.post("/api/projects")
def new_project(body: ProjectIn):
    return db.one("INSERT INTO projects (id, name, instructions) VALUES (%s, %s, %s) RETURNING *",
                  uuid.uuid4().hex, body.name, body.instructions)


@app.put("/api/projects/{pid}")
def update_project(pid: str, body: ProjectIn):
    project(pid)
    return db.one("UPDATE projects SET name=%s, instructions=%s WHERE id=%s RETURNING *", body.name, body.instructions, pid)


@app.delete("/api/projects/{pid}")
def delete_project(pid: str):
    """Its documents go too; its conversations stay, outside any project."""
    project(pid)
    for d in knowledge.list_documents(pid):
        knowledge.delete(d["id"])
    return {"ok": db.run("DELETE FROM projects WHERE id=%s", pid) > 0}


# --- schedules -----------------------------------------------------------
@app.get("/api/schedules")
def list_schedules():
    return schedules.rows()


@app.post("/api/schedules")
def new_schedule(body: ScheduleIn):
    if body.model not in config.MODELS or body.level not in config.MODELS[body.model]["levels"]:
        raise HTTPException(400, "unknown model or thinking level")
    try:
        ready = schedules.prepare(body.title, body.prompt, body.first_run, body.repeat)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return schedules.create(ready, body.model, body.level, body.connectors)


@app.post("/api/schedules/{sid}/enabled")
def enable_schedule(sid: str, body: EnabledIn):
    try:
        return {"ok": schedules.set_enabled(sid, body.enabled)}
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@app.post("/api/schedules/{sid}/run")
async def run_schedule(sid: str):
    row = db.one("SELECT * FROM schedules WHERE id=%s", sid)
    if not row:
        raise HTTPException(404, "schedule not found")
    try:
        return {"conversation_id": scheduler.launch(row)}
    except turns.Busy:
        raise HTTPException(409, "這個排程正在執行") from None


@app.delete("/api/schedules/{sid}")
def delete_schedule(sid: str):
    return {"ok": db.run("DELETE FROM schedules WHERE id=%s", sid) > 0}


# --- connectors ----------------------------------------------------------
@app.exception_handler(connectors.ConnectorError)
async def connector_error(_, e):
    return JSONResponse({"detail": str(e)}, 400)


def connector(xid):
    if not (row := connectors.get(xid)):
        raise HTTPException(404, "connector not found")
    return row


@app.get("/api/connectors")
async def list_connectors():
    shown = ("name", "icon", "url", "description", "publisher", "auth", "access", "token_url", "token_help",
             "oauth_url", "oauth_help")
    return {"ready": bool(config.SECRET_KEY),
            "catalog": [{"id": k, **{f: e[f] for f in shown if f in e},
                         **({"redirect_uri": connectors.redirect_uri(e["issuer"])} if "issuer" in e else {})}
                        for k, e in connectors.CATALOG.items()],
            "connected": [await connectors.public_view(r) for r in connectors.rows()]}


@app.post("/api/connectors")
async def add_connector(body: ConnectorIn):
    return await connectors.public_view(await connectors.create(**body.model_dump()))


@app.post("/api/connectors/{xid}/authorize")
async def authorize_connector(xid: str, request: Request, response: Response):
    if str(request.base_url).rstrip("/") != config.PUBLIC_URL:
        raise HTTPException(400, f"請改用 {config.PUBLIC_URL} 開啟本站再連接")  # the cookie must match the callback host
    session = request.cookies.get("agent_session") or secrets.token_urlsafe(32)
    url = await connectors.authorize(connector(xid), session)
    # Lax: the cookie must survive the top-level redirect back from the provider.
    response.set_cookie("agent_session", session, httponly=True, samesite="lax", max_age=3600,
                        secure=config.PUBLIC_URL.startswith("https://"))
    return {"url": url}


@app.get("/oauth/{issuer}/callback")
async def oauth_callback(issuer: str, request: Request):
    try:
        await connectors.finish(str(request.url), request.cookies.get("agent_session", ""))
        outcome = "ok"
    except (OAuthError, ValueError):  # ValueError: no session cookie, or the tools could not be listed
        outcome = "failed"
    return RedirectResponse(f"/#connected={outcome}", 303)


@app.post("/api/connectors/{xid}/refresh")
async def refresh_connector(xid: str):
    return await connectors.public_view(await connectors.refresh(connector(xid)))


@app.post("/api/connectors/{xid}/policy")
async def connector_policy(xid: str, body: PolicyIn):
    connectors.set_policy(connector(xid), body.tools, body.policy)
    return await connectors.public_view(connector(xid))


@app.delete("/api/connectors/{xid}")
async def delete_connector(xid: str):
    await connectors.remove(connector(xid))
    return {"ok": True}


@app.get("/api/instructions")
def get_instructions():
    return {"text": db.get_setting("instructions")}


@app.put("/api/instructions")
def set_instructions(body: InstructionsIn):
    db.set_setting("instructions", body.text.strip())
    return {"text": db.get_setting("instructions")}


@app.get("/api/memories")
def memories():
    return db.list_memories()


@app.delete("/api/memories/{mid}")
def delete_memory(mid: int):
    return {"ok": db.run("DELETE FROM memories WHERE id=%s", mid) > 0}


# --- knowledge base ------------------------------------------------------
@app.get("/api/documents")
def documents(project_id: str | None = None):
    return knowledge.list_documents(project_id)


@app.post("/api/documents")
async def add_document(file: UploadFile, project_id: str | None = None):
    if project_id:
        project(project_id)
    data = await file.read(config.MAX_UPLOAD + 1)
    if len(data) > config.MAX_UPLOAD:
        raise HTTPException(413, "檔案上限 8 MB")
    try:
        return knowledge.add(file.filename or "file", data, project_id)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@app.post("/api/documents/{did}/retry")
async def retry_document(did: str):
    knowledge.retry(did)
    return {"ok": True}


@app.delete("/api/documents/{did}")
def delete_document(did: str):
    return {"ok": knowledge.delete(did)}


@app.get("/api/extensions")
def list_extensions():
    return db.list_extensions()


@app.post("/api/extensions/{eid}/status")
def set_status(eid: str, body: StatusIn):
    if not db.run("UPDATE extensions SET status=%s WHERE id=%s", body.status, eid):
        raise HTTPException(404)
    return db.get_extension(eid)


@app.delete("/api/extensions/{eid}")
def delete_extension(eid: str):
    return {"ok": db.run("DELETE FROM extensions WHERE id=%s", eid) > 0}


app.mount("/", StaticFiles(directory=config.ROOT / "static", html=True), name="static")
