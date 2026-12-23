"""Turns untrusted files (PDF, Word, Excel, web pages) into text, inside the sandbox.

Parsers of complex formats are a classic attack surface, so they never run in the web process.
"""
import json

from . import sandbox

SUFFIXES = {".pdf", ".docx", ".xlsx", ".txt", ".md", ".csv", ".json", ".html", ".htm"}
SCRIPT = r'''
import json, os, sys
name = next(n for n in os.listdir(".") if n.startswith("input"))
ext = os.path.splitext(name)[1]
data = open(name, "rb").read()
def decode(b):
    for enc in ("utf-8-sig", "big5hkscs", "gb18030"):
        try: return b.decode(enc)
        except UnicodeDecodeError: pass
    return b.decode("utf-8", "replace")
pages = []
if ext == ".pdf":
    from pypdf import PdfReader
    pages = [[i, p.extract_text() or ""] for i, p in enumerate(PdfReader(name).pages[:2000], 1)]
elif ext == ".docx":
    from docx import Document
    from docx.table import Table
    out = []
    for block in Document(name).iter_inner_content():
        if isinstance(block, Table):
            out += [" | ".join(c.text.strip() for c in r.cells) for r in block.rows]
        else: out.append(block.text)
    pages = [[None, "\n".join(out)]]
elif ext == ".xlsx":
    from openpyxl import load_workbook
    for ws in load_workbook(name, read_only=True, data_only=True):
        rows = [" | ".join("" if v is None else str(v) for v in r) for r in ws.iter_rows(values_only=True)]
        pages.append([None, "[" + ws.title + "]\n" + "\n".join(r for r in rows if r.strip(" |"))])
elif ext in (".html", ".htm"):
    import trafilatura
    text = decode(data)
    pages = [[None, trafilatura.extract(text, include_links=True, include_tables=True, output_format="markdown", with_metadata=True)
              or trafilatura.html2txt(text) or ""]]
else:
    pages = [[None, decode(data)]]
json.dump([[p, t.replace("\x00", "")] for p, t in pages if t.strip()], open("out.json", "w"), ensure_ascii=False)
'''


async def extract(data: bytes, suffix: str) -> list[tuple[int | None, str]]:
    """Returns [(page number or None, text)]."""
    if suffix not in SUFFIXES:
        raise ValueError(f"unsupported file type {suffix}")
    r = await sandbox.run_python(SCRIPT, {"input" + suffix: data})
    if r["timed_out"]:
        raise ValueError("file took too long to read")
    if r["exit_code"] != 0 or "out.json" not in r["files"]:
        raise ValueError("file could not be read: " + (r["stderr"].strip().splitlines() or ["unknown error"])[-1][:200])
    return [(int(p) if p else None, str(t)) for p, t in json.loads(r["files"]["out.json"])]
