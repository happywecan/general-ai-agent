"""Runs INSIDE the container. stdin: JSON job, stdout: JSON result.

Files travel through stdin/stdout, so no host directory is ever mounted.
The host treats everything printed here as untrusted.
"""
import base64
import json
import os
import subprocess
import sys

WORK = "/work"
MAX_TEXT = 20_000
MAX_FILE = 8 * 1024 * 1024
MAX_TOTAL = 16 * 1024 * 1024


def read_capped(path):
    with open(path, "rb") as f:
        data = f.read(MAX_TEXT + 1)
    text = data[:MAX_TEXT].decode("utf-8", "replace")
    return text + ("\n...[truncated]" if len(data) > MAX_TEXT else "")


def main():
    job = json.load(sys.stdin)
    os.chdir(WORK)
    before = {}
    for name, b64 in job.get("files", {}).items():
        data = base64.b64decode(b64)
        with open(os.path.join(WORK, os.path.basename(name)), "wb") as f:
            f.write(data)
        before[os.path.basename(name)] = data
    with open("/tmp/main.py", "w") as f:
        f.write(job["code"])
    # Output goes to size-limited tmpfs files, so a print loop cannot fill our memory.
    with open("/tmp/out", "wb") as out, open("/tmp/err", "wb") as err:
        try:
            code = subprocess.run(
                [sys.executable, "/tmp/main.py"], stdout=out, stderr=err,
                stdin=subprocess.DEVNULL, timeout=job.get("timeout", 30), cwd=WORK,
            ).returncode
            timed_out = False
        except subprocess.TimeoutExpired:
            code, timed_out = -1, True
    files, total, skipped = {}, 0, []
    for name in sorted(os.listdir(WORK)):
        path = os.path.join(WORK, name)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        size = os.path.getsize(path)
        if size > MAX_FILE or total + size > MAX_TOTAL:
            skipped.append(name)
            continue
        with open(path, "rb") as f:
            data = f.read()
        if before.get(name) == data:
            continue
        total += size
        files[name] = base64.b64encode(data).decode()
    json.dump({"exit_code": code, "timed_out": timed_out, "stdout": read_capped("/tmp/out"),
               "stderr": read_capped("/tmp/err"), "files": files, "skipped_files": skipped}, sys.stdout)


main()
