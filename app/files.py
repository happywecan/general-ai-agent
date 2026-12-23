"""Per-conversation files. Names come from users, the model and the sandbox: all untrusted."""
import re
import shutil
from pathlib import Path

from . import config

INLINE_IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".gif": "image/gif", ".webp": "image/webp"}
MAX_FILES = 50
MAX_CONVERSATION_BYTES = 64 * 1024 * 1024


def safe_name(name: str) -> str:
    name = re.sub(r"[^\w.\- ]", "_", Path(name.replace("\\", "/")).name).strip(" .")
    if not name:
        raise ValueError("invalid file name")
    stem, dot, ext = name.rpartition(".")
    return f"{stem[:80]}.{ext[:10]}" if dot and stem else name[:80]


def folder(cid: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", cid):
        raise ValueError("invalid conversation id")
    return config.FILES_DIR / cid


def path_of(cid: str, name: str) -> Path:
    return folder(cid) / safe_name(name)


def list_files(cid: str) -> list[Path]:
    d = folder(cid)
    return sorted(p for p in d.iterdir() if p.is_file() and not p.is_symlink()) if d.exists() else []


def save(cid: str, name: str, data: bytes) -> str:
    path = path_of(cid, name)
    others = [p for p in list_files(cid) if p != path]
    if len(others) >= MAX_FILES or sum(p.stat().st_size for p in others) + len(data) > MAX_CONVERSATION_BYTES:
        raise ValueError("conversation file quota exceeded")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path.name


def delete_all(cid: str):
    shutil.rmtree(folder(cid), ignore_errors=True)
