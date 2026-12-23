"""Web search and page reading."""
import re

import httpx2

from . import approvals, llm, parsing, safe_http

MAX_PAGE = 5 * 1024 * 1024
MAX_TEXT = 30_000


async def search(ctx, query) -> tuple[dict, list[dict]]:
    """Google Search through a model that supports it. No sources means it did not really search."""
    response = await llm.google_search(ctx, query)
    candidate = (response.candidates or [None])[0]
    meta = candidate and candidate.grounding_metadata
    chunks = [c.web for c in (meta and meta.grounding_chunks) or [] if c.web and c.web.uri]
    if not chunks:
        raise ValueError("the search returned no sources; do not present an answer as if it was looked up")
    sources = []
    for c in chunks:
        ctx.web_refs += 1
        sources.append({"ref": f"W{ctx.web_refs}", "title": c.title or c.uri, "url": c.uri})
    # Put [W1] markers where Google says each source supports the text. Offsets are UTF-8 bytes.
    text = (response.text or "").encode()
    for s in sorted(meta.grounding_supports or [], key=lambda s: s.segment.end_index or 0, reverse=True):
        marks = "".join(f"[{sources[i]['ref']}]" for i in s.grounding_chunk_indices or [] if i < len(sources))
        end = s.segment.end_index or 0
        text = text[:end] + marks.encode() + text[end:]
    return {"summary": text.decode("utf-8", "replace"), "sources": sources}, list(meta.web_search_queries or [])


def same_page(url):
    """Spellings of one address: http/https, #fragment, trailing slash, index.html. The query always counts."""
    url = re.sub(r"^http://", "https://", url.split("#")[0])
    return re.sub(r"/(index\.html?)?$", "", url)


def was_seen(url, text) -> bool:
    found = re.findall(r"https?://[^\s<>\"'\u3000-\u303f\uff00-\uffef\u4e00-\u9fff]+", text)
    known = {same_page(u) for u in found} | {same_page(u.rstrip(".,;:!?)]}*_")) for u in found}
    return same_page(url) in known


async def fetch(url) -> tuple[str, str, str]:
    """Returns (final address, title, text). The page itself is parsed in the sandbox."""
    safe_http.check_url(url)
    body = bytearray()
    async with safe_http.client(follow_redirects=True, max_redirects=5,
                                headers={"User-Agent": "Mozilla/5.0 (compatible; general-ai-agent)"}) as http:
        try:
            async with http.stream("GET", url) as r:
                if r.status_code >= 400:
                    raise ValueError(f"the site answered HTTP {r.status_code}")
                kind = r.headers.get("content-type", "").split(";")[0].strip().lower()
                async for piece in r.aiter_bytes():
                    body += piece
                    if len(body) > MAX_PAGE:
                        raise ValueError("the page is too large")
                final = str(r.url)
        except httpx2.HTTPError as e:
            raise ValueError(f"could not open the page: {type(e).__name__}") from None
    suffix = {"text/html": ".html", "application/xhtml+xml": ".html", "application/pdf": ".pdf",
              "application/json": ".json", "text/csv": ".csv"}.get(kind, ".txt" if kind.startswith("text/") else "")
    if not suffix:
        raise ValueError(f"cannot read content of type {kind or 'unknown'}")
    text = "\n\n".join(t for _, t in await parsing.extract(bytes(body), suffix))
    title = re.search(r"^title: (.+)$", text[:2000], re.M)
    return final, title[1][:200] if title else final, text


async def read(ctx, url) -> dict:
    """A URL the model composed itself could smuggle private data out, so only URLs that already
    appeared in the user's messages, search results or read pages open without asking."""
    if not was_seen(url, ctx.seen):
        answer = await approvals.ask(ctx, name="read_url", args={"url": url}, reason="new_url")
        if answer["decision"] == "deny":
            return {"error": "The user declined opening this address. Do not retry it."}
    final, title, text = await fetch(url)
    ctx.web_refs += 1
    out = text[:MAX_TEXT] + ("\n...[truncated]" if len(text) > MAX_TEXT else "")
    ctx.seen += "\n" + out
    return {"content": out, "sources": [{"ref": f"W{ctx.web_refs}", "url": final, "title": title}]}

