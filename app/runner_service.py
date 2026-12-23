"""Tiny internal service that turns {code, files} into one throwaway sandbox container."""
import asyncio
import base64

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from . import config, sandbox, telemetry

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
telemetry.setup("runner", app)


class Job(BaseModel):
    code: str = Field(max_length=200_000)
    timeout: int = Field(config.SANDBOX_TIMEOUT, ge=1, le=config.SANDBOX_TIMEOUT)
    files: dict[str, str] = Field(default_factory=dict)


@app.get("/health")
async def health():
    if not await sandbox.available():
        raise HTTPException(503, "Docker or the sandbox image is unavailable")
    return {"ok": True}


@app.post("/run")
async def run(job: Job, request: Request):
    inputs = {n: base64.b64decode(d) for n, d in job.files.items()}
    task = asyncio.create_task(sandbox.run_python(job.code, inputs, job.timeout))
    while not (await asyncio.wait({task}, timeout=0.5))[0]:
        if await request.is_disconnected():  # the user pressed Stop
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise HTTPException(499)
    try:
        r = task.result()
    except sandbox.SandboxError as e:
        raise HTTPException(422, str(e)) from None
    r["files"] = {n: base64.b64encode(d).decode() for n, d in r["files"].items()}
    return r
