"""Read-only copies of a conversation. Only what was said is copied: no tool data, files or document excerpts."""
import re
import secrets

from . import db


def snapshot(cid) -> dict:
    messages, sources = [], {}
    for m in db.get_messages(cid):
        blocks = m["ui"]["blocks"]
        for b in blocks:
            for s in b.get("sources") or []:
                if s["ref"].startswith("W"):
                    sources[s["ref"]] = {k: s[k] for k in ("ref", "title", "url")}
        text = "\n\n".join(b["text"] for b in blocks if b["type"] == "text" and b["text"])
        text = re.sub(r"\s*\[K\d+(?:\s*,\s*[KW]\d+)*\]", "", text)  # refs to private documents
        role = "user" if m["role"] == "user" else "model"
        if not text:
            continue
        if messages and role == "model" and messages[-1]["role"] == "model":
            messages[-1]["text"] += "\n\n" + text
        else:
            messages.append({"role": role, "text": text})
    used = set(re.findall(r"W\d+", " ".join(m["text"] for m in messages)))
    return {"title": db.get_conversation(cid)["title"], "messages": messages,
            "sources": [s for r, s in sources.items() if r in used]}


def get(cid):
    return db.one("SELECT token, updated FROM shares WHERE conversation_id=%s", cid)


def save(cid):
    """Updating keeps the same link."""
    return db.one("INSERT INTO shares (token, conversation_id, snapshot) VALUES (%s, %s, %s) "
                  "ON CONFLICT (conversation_id) DO UPDATE SET snapshot=excluded.snapshot, updated=now() "
                  "RETURNING token, updated", secrets.token_urlsafe(24), cid, db.dumps(snapshot(cid)))


def markdown(cid) -> str:
    s = snapshot(cid)
    parts = [f"# {s['title']}"] + [f"## {'你' if m['role'] == 'user' else 'AI'}\n\n{m['text']}" for m in s["messages"]]
    if s["sources"]:
        parts.append("## 來源\n\n" + "\n".join(f"- [{x['ref']}] [{x['title']}](<{x['url']}>)" for x in s["sources"]))
    return "\n\n".join(parts) + "\n"
