"""Needs Docker and the sandbox image (docker compose build). Tries to break out."""
import asyncio
import shutil
import subprocess

import pytest

from app import config, extensions, sandbox

pytestmark = pytest.mark.skipif(
    not shutil.which("docker") or subprocess.run(
        ["docker", "image", "inspect", config.SANDBOX_IMAGE], capture_output=True).returncode != 0,
    reason="sandbox image not available")


async def test_files_roundtrip_and_chart():
    r = await sandbox.run_python(
        "import matplotlib.pyplot as p\nprint(open('in.txt').read())\np.title('中文')\np.plot([1,2])\np.savefig('c.png')",
        {"in.txt": b"hello"})
    assert r["exit_code"] == 0 and r["stdout"] == "hello\n" and r["stderr"] == ""
    assert list(r["files"]) == ["c.png"] and r["files"]["c.png"].startswith(b"\x89PNG")


async def test_isolation():
    r = await sandbox.run_python("""
import os, socket
def attempt(name, fn):
    try: fn(); print(name, 'ALLOWED')
    except Exception as e: print(name, 'blocked')
attempt('network', lambda: socket.create_connection(('1.1.1.1', 443), 3))
attempt('dns', lambda: socket.getaddrinfo('example.com', 443))
attempt('rootfs', lambda: open('/usr/x', 'w'))
attempt('setuid', lambda: os.setuid(0))
attempt('docker', lambda: os.stat('/var/run/docker.sock'))
print('uid', os.getuid(), 'secret', any('GEMINI' in k for k in os.environ))
print([l for l in open('/proc/self/status') if l.startswith('CapEff')][0].split()[1])
""")
    assert "ALLOWED" not in r["stdout"] and r["stdout"].count("blocked") == 5
    assert "uid 65534 secret False" in r["stdout"] and "0000000000000000" in r["stdout"]


async def test_resource_limits():
    async def memory():
        r = None
        try:
            r = await sandbox.run_python("x = bytearray(2_000_000_000)\nx[::4096] = b'1' * len(x[::4096])\nprint('survived')")
        except sandbox.SandboxError:
            return
        assert r["exit_code"] != 0 and "survived" not in r["stdout"]

    async def disk():
        r = await sandbox.run_python("open('big','wb').write(b'0'*200_000_000)")
        assert "No space left" in r["stderr"]

    async def endless():
        r = await sandbox.run_python("while True: print('x' * 1000)", timeout=3)
        assert (r["timed_out"] or r["exit_code"] != 0) and len(r["stdout"]) < 25_100

    await asyncio.gather(memory(), disk(), endless())


async def test_cancel_removes_container(monkeypatch):
    names, original = [], sandbox.docker_args
    monkeypatch.setattr(sandbox, "docker_args", lambda n: names.append(n) or original(n))

    def exists():
        return bool(subprocess.run(["docker", "ps", "-aq", "--filter", f"name={names[0]}"], capture_output=True).stdout)

    task = asyncio.create_task(sandbox.run_python("import time; time.sleep(25)"))
    await asyncio.sleep(2)
    assert exists()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert not exists()


async def test_python_plugin():
    spec = {"runtime": "python", "source": "def run(a, b):\n    return {'sum': a + b}",
            "parameters": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}, "required": ["a", "b"]}}
    r, _ = await extensions.run_plugin("0" * 32, spec, {"a": 1, "b": 2})
    assert '{"sum": 3}' in r["stdout"]
    with pytest.raises(ValueError):
        await extensions.run_plugin("0" * 32, spec, {"a": "x", "b": 2})
