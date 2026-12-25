"""Knowledge base (RAG): upload -> parse -> chunk -> embed -> hybrid search with citations.

The documents table doubles as the job queue: 'processing' rows are picked up with SKIP LOCKED,
so nothing is lost on restart and several instances could share the work.
"""
import asyncio
import hashlib
import logging
import re
import uuid
from pathlib import Path

import psycopg

from . import config, db, files, llm, parsing, telemetry

log = logging.getLogger(__name__)
CHUNK, OVERLAP, BATCH, MAX_CHUNKS = 900, 150, 50, 5000
_wake = asyncio.Event()


def _path(doc_id):
    return config.DATA_DIR / "knowledge" / doc_id


# --- text ----------------------------------------------------------------
def chunk(text: str) -> list[str]:
    """~900 characters with overlap, cut at a paragraph or sentence end when there is one."""
    text, out, start = re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text)).strip(), [], 0
    while start < len(text):
        end = min(start + CHUNK, len(text))
        if end < len(text):
            window = text[start + CHUNK // 2:end]
            for pattern in (r"\n\n", r"\n", r"[。！？!?]|\.\s", r"\s"):
                if cuts := list(re.finditer(pattern, window)):
                    end = start + CHUNK // 2 + cuts[-1].end()
                    break
        if piece := text[start:end].strip():
            out.append(piece)
        if end >= len(text):
            break
        start = end - OVERLAP
    return out


def tokens(text: str) -> str:
    """PostgreSQL has no Chinese word splitting, so CJK runs are indexed as character pairs."""
    out = []
    for run in re.findall(r"[a-z0-9_]+|[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]+", text.lower()):
        out += [run[i:i + 2] for i in range(len(run) - 1)] if ord(run[0]) > 0x3000 and len(run) > 1 else [run]
    return " ".join(out)


# --- documents -----------------------------------------------------------
def list_documents(uid, project_id=None, agent_id=None):
    """The documents of one project or agent, or those for every conversation."""
    return db.rows("SELECT id, name, bytes, status, error, chunks, created FROM documents "
                   "WHERE user_id=%s AND project_id IS NOT DISTINCT FROM %s::text "
                   "AND agent_id IS NOT DISTINCT FROM %s::text ORDER BY created DESC, id", uid, project_id, agent_id)


def add(uid, name: str, data: bytes, project_id=None, agent_id=None) -> dict:
    name = files.safe_name(name)
    if Path(name).suffix.lower() not in parsing.SUFFIXES:
        raise ValueError("支援的格式：" + "、".join(sorted(s[1:] for s in parsing.SUFFIXES)))
    if not data:
        raise ValueError("檔案是空的")
    doc_id = uuid.uuid4().hex
    _path(doc_id).parent.mkdir(parents=True, exist_ok=True)
    _path(doc_id).write_bytes(data)
    try:
        row = db.one("INSERT INTO documents (id, name, sha256, bytes, embedding_model, project_id, "
                     "agent_id, user_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                     "RETURNING id, name, bytes, status, error, chunks, created",
                     doc_id, name, hashlib.sha256(data).hexdigest(), len(data), config.EMBEDDING_MODEL, project_id, agent_id, uid)
    except psycopg.errors.UniqueViolation:
        _path(doc_id).unlink()
        raise ValueError("這份文件已經在知識庫裡了") from None
    _wake.set()
    return row


def delete(uid, doc_id) -> bool:
    found = db.run("DELETE FROM documents WHERE id=%s AND user_id=%s", doc_id, uid) > 0
    if found:
        _path(doc_id).unlink(missing_ok=True)
    return found


def retry(uid, doc_id):
    db.run("UPDATE documents SET status='processing', error='', attempts=0 WHERE id=%s AND user_id=%s AND status='failed'", doc_id, uid)
    _wake.set()


async def ingest(doc):
    with telemetry.span("ingest_document", document__id=doc["id"], document__bytes=doc["bytes"]) as s:
        pages = await parsing.extract(_path(doc["id"]).read_bytes(), Path(doc["name"]).suffix.lower())
        pieces = [(page, text) for page, body in pages for text in chunk(body)]
        if not pieces:
            raise ValueError("找不到文字，可能是掃描檔或圖片")
        if len(pieces) > MAX_CHUNKS:
            raise ValueError(f"文件太長（{len(pieces)} 段，上限 {MAX_CHUNKS}）")
        vectors = []
        for i in range(0, len(pieces), BATCH):
            vectors += await llm.embed([f"title: {doc['name']} | text: {t}" for _, t in pieces[i:i + BATCH]])
        with db.connection() as c:  # chunks and 'ready' appear together
            c.execute("DELETE FROM chunks WHERE document_id=%s", (doc["id"],))
            c.cursor().executemany(
                "INSERT INTO chunks (document_id, position, page, text, embedding, search) "
                "VALUES (%s, %s, %s, %s, %s::vector, to_tsvector('simple', %s))",
                [(doc["id"], n, page, db.clean(text), str(v), tokens(doc["name"] + " " + text))
                 for n, ((page, text), v) in enumerate(zip(pieces, vectors, strict=True))])
            c.execute("UPDATE documents SET status='ready', error='', chunks=%s WHERE id=%s", (len(pieces), doc["id"]))
        s.set_attribute("document.chunks", len(pieces))
        log.info("document_ready", extra={"document_id": doc["id"], "chunks": len(pieces)})


async def worker():
    global _wake
    _wake = asyncio.Event()  # belongs to the running event loop
    while True:
        _wake.clear()
        doc = db.one("UPDATE documents SET attempts=attempts+1 WHERE id=(SELECT id FROM documents "
                     "WHERE status='processing' ORDER BY created LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING *")
        if not doc:
            await _wake.wait()
            continue
        try:
            if doc["attempts"] > 3:
                raise ValueError("處理多次仍失敗")
            await ingest(doc)
        except Exception as e:
            log.warning("document_failed", exc_info=True, extra={"document_id": doc["id"]})
            db.run("UPDATE documents SET status='failed', error=%s WHERE id=%s",
                   telemetry.redact(str(e))[:300], doc["id"])


# --- search --------------------------------------------------------------
SEARCH = """
WITH semantic AS (
  SELECT id, row_number() OVER (ORDER BY distance) AS rank, 1 - distance AS similarity FROM (
    SELECT c.id, c.embedding <=> %(vector)s::vector AS distance
    FROM chunks c JOIN documents d ON d.id = c.document_id 
    WHERE d.user_id = %(user)s AND (d.project_id IS NULL OR d.project_id = %(project)s::text)
      AND (d.agent_id IS NULL OR d.agent_id = %(agent)s::text)
    ORDER BY c.embedding <=> %(vector)s::vector LIMIT 40) nearest
), keyword AS (
  SELECT id, row_number() OVER (ORDER BY score DESC, id) AS rank FROM (
    SELECT c.id, ts_rank_cd(c.search, q) AS score
    FROM chunks c JOIN documents d ON d.id = c.document_id, (SELECT replace(plainto_tsquery('simple', %(tokens)s)::text, '&', '|')::tsquery AS q) query
    WHERE c.search @@ q AND d.user_id = %(user)s AND (d.project_id IS NULL OR d.project_id = %(project)s::text)
      AND (d.agent_id IS NULL OR d.agent_id = %(agent)s::text) ORDER BY score DESC, c.id LIMIT 40) matches
)
SELECT c.id, d.name, c.page, c.text, semantic.similarity
FROM semantic FULL JOIN keyword USING (id) JOIN chunks c USING (id) JOIN documents d ON d.id = c.document_id
ORDER BY coalesce(1.0 / (60 + semantic.rank), 0) + coalesce(1.0 / (60 + keyword.rank), 0) DESC, c.id
LIMIT %(limit)s
"""


async def search(uid, query: str, project_id=None, agent_id=None, limit=6) -> list[dict]:
    """Meaning (vectors) and exact words (full text) are ranked separately, then merged with RRF."""
    [vector] = await llm.embed([f"task: question answering | query: {query}"])
    with telemetry.span("knowledge_search") as s:
        with db.connection() as c:
            # Keep walking the index until enough rows pass the project filter.
            c.execute("SET LOCAL hnsw.iterative_scan = strict_order")
            found = c.execute(SEARCH, {"user": uid, "project": project_id, "agent": agent_id, "vector": str(vector), "tokens": tokens(query), "limit": limit}).fetchall()
        s.set_attribute("knowledge.results", len(found))
    return found


def names(uid, project_id=None, agent_id=None) -> list[str]:
    return [r["name"] for r in db.rows("SELECT name FROM documents WHERE status='ready' AND user_id=%s "
                                       "AND (project_id IS NULL OR project_id=%s::text) "
                                       "AND (agent_id IS NULL OR agent_id=%s::text) ORDER BY created, id LIMIT 50",
                                       uid, project_id, agent_id)]
