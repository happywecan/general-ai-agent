"""Host side of the code sandbox. Fails closed: no Docker means no execution."""
import asyncio
import base64
import json
import uuid

import httpx

from . import config, files, telemetry

MAX_OUTPUT = 24 * 1024 * 1024
MAX_INPUT = 32 * 1024 * 1024
_slots = asyncio.Semaphore(2)


class SandboxError(Exception):
    pass


def docker_args(name: str) -> list[str]:
    return [
        "docker", "run", "--rm", "-i", "--name", name, "--pull", "never",
        "--network", "none",                       # no exfiltration, no LAN access
        "--read-only",                             # immutable root filesystem
        "--tmpfs", "/work:rw,nosuid,nodev,size=64m,mode=1777",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m,mode=1777",  # noqa: S108
        "--user", "65534:65534",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--memory", "512m", "--memory-swap", "512m", "--cpus", "1", "--pids-limit", "128",
        "--log-driver", "none",
        config.SANDBOX_IMAGE,
    ]


async def _quiet(*cmd) -> int:
    try:
        p = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        return await asyncio.wait_for(p.wait(), 10)
    except (FileNotFoundError, TimeoutError):
        return 1


async def available() -> bool:
    if config.SANDBOX_URL:
        try:
            async with httpx.AsyncClient(timeout=5, trust_env=False) as c:
                return (await c.get(config.SANDBOX_URL + "/health")).status_code == 200
        except httpx.HTTPError:
            return False
    return await _quiet("docker", "image", "inspect", config.SANDBOX_IMAGE) == 0


async def _communicate(proc, payload: bytes) -> tuple[bytes, bytes]:
    async def feed():
        try:
            proc.stdin.write(payload)
            await proc.stdin.drain()
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass

    async def read(stream, limit):
        buf = bytearray()
        while chunk := await stream.read(65536):
            buf += chunk
            if len(buf) > limit:
                raise SandboxError("sandbox output too large")
        return bytes(buf)

    _, out, err = await asyncio.gather(feed(), read(proc.stdout, MAX_OUTPUT), read(proc.stderr, 65536))
    await proc.wait()
    return out, err


async def _run_remote(code, inputs, timeout) -> dict:
    body = {"code": code, "timeout": timeout,
            "files": {n: base64.b64encode(d).decode() for n, d in inputs.items()}}
    try:
        async with httpx.AsyncClient(timeout=timeout * 3 + 30, trust_env=False) as c:
            r = await c.post(config.SANDBOX_URL + "/run", json=body)
    except httpx.HTTPError as e:
        raise SandboxError(f"sandbox service unavailable: {type(e).__name__}") from None
    if r.status_code != 200:
        raise SandboxError(r.text[:1000])
    result = r.json()
    result["files"] = {n: base64.b64decode(d) for n, d in result["files"].items()}
    return result


async def run_python(code: str, inputs: dict[str, bytes] | None = None,
                     timeout: int = config.SANDBOX_TIMEOUT) -> dict:
    with telemetry.span("sandbox", sandbox__input_files=len(inputs or {})) as s:
        r = await _run_python(code, inputs, timeout)
        s.set_attributes({"sandbox.exit_code": r["exit_code"], "sandbox.timed_out": r["timed_out"]})
        return r


async def _run_python(code: str, inputs: dict[str, bytes] | None = None,
                     timeout: int = config.SANDBOX_TIMEOUT) -> dict:
    """Returns {exit_code, timed_out, stdout, stderr, files: {name: bytes}, skipped_files}."""
    inputs = inputs or {}
    if sum(map(len, inputs.values())) > MAX_INPUT:
        raise SandboxError("input files too large for the sandbox")
    if config.SANDBOX_URL:
        return await _run_remote(code, inputs, timeout)
    payload = json.dumps({"code": code, "timeout": timeout, "files": {
        n: base64.b64encode(d).decode() for n, d in inputs.items()}}).encode()
    name = f"agent-sbx-{uuid.uuid4().hex[:12]}"
    async with _slots:
        try:
            proc = await asyncio.create_subprocess_exec(
                *docker_args(name), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except FileNotFoundError:
            raise SandboxError("Docker is not installed; code execution is disabled") from None
        done = False
        try:
            # The runner enforces `timeout`; this outer limit covers a hung or hostile container.
            out, err = await asyncio.wait_for(_communicate(proc, payload), timeout + 15)
            done = True
        except TimeoutError:
            raise SandboxError("sandbox timed out and was killed") from None
        finally:
            if not done:  # also reached when the user presses Stop
                await asyncio.shield(_quiet("docker", "rm", "-f", name))
                if proc.returncode is None:
                    proc.kill()
    if proc.returncode != 0:
        detail = err.decode("utf-8", "replace")[-500:]
        raise SandboxError(f"sandbox failed (is Docker running and the image built?): {detail}")
    try:
        r = json.loads(out)
        result = {"exit_code": int(r["exit_code"]), "timed_out": bool(r["timed_out"]),
                  "stdout": str(r["stdout"])[:25_000], "stderr": str(r["stderr"])[:25_000],
                  "skipped_files": [str(s)[:100] for s in r["skipped_files"]][:50], "files": {}}
        for n, b64 in list(r["files"].items())[:files.MAX_FILES]:
            result["files"][files.safe_name(n)] = base64.b64decode(b64)
        return result
    except (ValueError, KeyError, TypeError, AttributeError):
        raise SandboxError("sandbox returned an invalid result") from None
