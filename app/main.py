import asyncio
import json
import logging
import secrets
import time
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, Response, UploadFile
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
    agent,
    approvals,
    config,
    connectors,
    db,
    files,
    import_sqlite,
    knowledge,
    sandbox,
    telemetry,
)

log = logging.getLogger(__name__)

running: dict[str, asyncio.Task] = {}


@asynccontextmanager
async def lifespan(_):
    db.init()
    config.FILES_DIR.mkdir(parents=True, exist_ok=True)
    import_sqlite.run()
    ingesting = asyncio.create_task(knowledge.worker())
    log.info("started", extra={"version": config.VERSION})
    yield
    ingesting.cancel()
    for task in list(running.values()):
        task.cancel()
    await asyncio.gather(ingesting, *running.values(), return_exceptions=True)
    db.close()


app = FastAPI(title="General AI Agent", lifespan=lifespan)

CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; connect-src 'self'; "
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


class TitleIn(BaseModel):
    title: str = Field(min_length=1, max_length=100)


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
def new_conversation():
    return db.create_conversation()


@app.get("/api/conversations/{cid}")
def read_conversation(cid: str):
    return {**conversation(cid), "running": cid in running, "approvals": approvals.waiting(cid),
            "messages": [{"role": m["role"], **m["ui"]} for m in db.get_messages(cid)]}


@app.patch("/api/conversations/{cid}")
def rename(cid: str, body: TitleIn):
    conversation(cid)
    db.run("UPDATE conversations SET title=%s WHERE id=%s", body.title, cid)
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
    if task := running.get(cid):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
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
    conv = conversation(cid)
    spec = config.MODELS.get(body.model)
    if not spec or body.level not in spec["levels"]:
        raise HTTPException(400, "unknown model or thinking level")
    text = body.text.strip()
    try:
        attachments = [files.safe_name(a) for a in body.attachments]
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    if not text and not attachments:
        raise HTTPException(400, "empty message")
    if any(not files.path_of(cid, a).is_file() for a in attachments):
        raise HTTPException(400, "attachment not found")
    if cid in running:
        raise HTTPException(409, "這個對話還在回覆中")

    if not db.one("SELECT 1 FROM messages WHERE conversation_id=%s", cid) and conv["title"] == "新對話":
        db.run("UPDATE conversations SET title=%s WHERE id=%s", (text or attachments[0]).split("\n")[0][:30], cid)
    db.add_messages(cid, [("user", agent.user_message(cid, text, attachments),
                           {"blocks": [{"type": "text", "text": text}], "files": attachments})])
    queue: asyncio.Queue = asyncio.Queue()

    # The agent runs as its own task: closing the tab does not lose the answer, only Stop cancels it.
    task = asyncio.create_task(agent.run(cid, body.model, body.level, body.connectors, queue.put_nowait))
    running[cid] = task

    def finished(_):
        running.pop(cid, None)
        queue.put_nowait(None)

    task.add_done_callback(finished)

    async def events():
        while (event := await queue.get()) is not None:
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        yield 'data: {"type": "done"}\n\n'

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})


@app.post("/api/conversations/{cid}/approvals/{aid}")
async def decide(cid: str, aid: str, body: DecisionIn):
    if not approvals.answer(cid, aid, body.model_dump()):
        raise HTTPException(404, "這個請求已經處理過或過期")
    return {"ok": True}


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


@app.get("/api/memories")
def memories():
    return db.list_memories()


@app.delete("/api/memories/{mid}")
def delete_memory(mid: int):
    return {"ok": db.run("DELETE FROM memories WHERE id=%s", mid) > 0}


# --- knowledge base ------------------------------------------------------
@app.get("/api/documents")
def documents():
    return knowledge.list_documents()


@app.post("/api/documents")
async def add_document(file: UploadFile):
    data = await file.read(config.MAX_UPLOAD + 1)
    if len(data) > config.MAX_UPLOAD:
        raise HTTPException(413, "檔案上限 8 MB")
    try:
        return knowledge.add(file.filename or "file", data)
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
