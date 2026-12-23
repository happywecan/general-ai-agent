import asyncio
import json
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import agent, config, db, files, sandbox

running: dict[str, asyncio.Task] = {}


@asynccontextmanager
async def lifespan(_):
    db.init()
    yield
    for task in list(running.values()):
        task.cancel()
    await asyncio.gather(*running.values(), return_exceptions=True)


app = FastAPI(title="General AI Agent", lifespan=lifespan)

CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; connect-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


@app.middleware("http")
async def guard(request: Request, call_next):
    # A custom header forces a CORS preflight, which we never grant: other sites cannot make
    # the browser send state-changing requests to this local server (CSRF).
    if request.method not in ("GET", "HEAD") and request.headers.get("x-agent-ui") != "1":
        return JSONResponse({"detail": "missing X-Agent-UI header"}, 403)
    response = await call_next(request)
    response.headers.setdefault("Content-Security-Policy", CSP)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers.setdefault("Cache-Control", "no-cache")
    return response


# Outermost: rejects foreign Host headers (DNS rebinding).
app.add_middleware(TrustedHostMiddleware, allowed_hosts=config.ALLOWED_HOSTS)


class ChatIn(BaseModel):
    text: str = Field("", max_length=50_000)
    model: str = config.DEFAULT_MODEL
    level: str = "low"
    attachments: list[str] = Field(default_factory=list, max_length=10)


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
    return {"ok": True}


@app.get("/api/config")
async def get_config():
    return {"models": config.MODELS, "default_model": config.DEFAULT_MODEL,
            "has_key": bool(config.GEMINI_API_KEY), "sandbox": await sandbox.available()}


@app.get("/api/conversations")
def conversations():
    return db.rows("SELECT * FROM conversations ORDER BY updated DESC LIMIT 200")


@app.post("/api/conversations")
def new_conversation():
    return db.create_conversation()


@app.get("/api/conversations/{cid}")
def read_conversation(cid: str):
    return {**conversation(cid), "running": cid in running,
            "messages": [{"role": m["role"], **m["ui"]} for m in db.get_messages(cid)]}


@app.patch("/api/conversations/{cid}")
def rename(cid: str, body: TitleIn):
    conversation(cid)
    db.run("UPDATE conversations SET title=? WHERE id=?", body.title, cid)
    return conversation(cid)


@app.delete("/api/conversations/{cid}")
async def delete_conversation(cid: str):
    conversation(cid)
    await stop(cid)
    db.run("DELETE FROM conversations WHERE id=?", cid)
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

    if not db.one("SELECT 1 FROM messages WHERE conversation_id=?", cid) and conv["title"] == "新對話":
        db.run("UPDATE conversations SET title=? WHERE id=?", (text or attachments[0]).split("\n")[0][:30], cid)
    db.add_messages(cid, [("user", agent.user_message(cid, text, attachments),
                           {"blocks": [{"type": "text", "text": text}], "files": attachments})])
    queue: asyncio.Queue = asyncio.Queue()

    # The agent runs as its own task: closing the tab does not lose the answer, only Stop cancels it.
    task = asyncio.create_task(agent.run(cid, body.model, body.level, queue.put_nowait))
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


@app.get("/api/memories")
def memories():
    return db.list_memories()


@app.delete("/api/memories/{mid}")
def delete_memory(mid: int):
    return {"ok": db.run("DELETE FROM memories WHERE id=?", mid) > 0}


@app.get("/api/extensions")
def list_extensions():
    return db.list_extensions()


@app.post("/api/extensions/{eid}/status")
def set_status(eid: str, body: StatusIn):
    if not db.run("UPDATE extensions SET status=? WHERE id=?", body.status, eid):
        raise HTTPException(404)
    return db.get_extension(eid)


@app.delete("/api/extensions/{eid}")
def delete_extension(eid: str):
    return {"ok": db.run("DELETE FROM extensions WHERE id=?", eid) > 0}


app.mount("/", StaticFiles(directory=config.ROOT / "static", html=True), name="static")
