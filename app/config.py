import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
SECRET_KEY = os.getenv("SECRET_KEY", "").strip()  # encrypts connector credentials at rest, signs login cookies
PUBLIC_URL = os.getenv("PUBLIC_URL", "http://localhost:8000").rstrip("/")  # OAuth redirects come back here


def _list(name):
    return {v.strip().lower() for v in os.getenv(name, "").split(",") if v.strip()}


# Login. Without any of these the app has a single local user and no login.
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
GOOGLE_ALLOWED_DOMAINS = _list("GOOGLE_ALLOWED_DOMAINS")  # Google Workspace domains
GOOGLE_ALLOWED_EMAILS = _list("GOOGLE_ALLOWED_EMAILS")    # single accounts, such as a personal Gmail
GOOGLE_METADATA_URL = "https://accounts.google.com/.well-known/openid-configuration"
# OAuth apps registered once by the administrator, so that users connect with one click.
GITHUB_CLIENT_ID = os.getenv("GITHUB_CLIENT_ID", "").strip()
GITHUB_CLIENT_SECRET = os.getenv("GITHUB_CLIENT_SECRET", "").strip()
# MCP servers on this machine or the internal network that connectors may use although their address is not public.
# Only the administrator can name them, as exact URLs. Plugins and web pages stay blocked.
LOCAL_MCP_URLS = frozenset(u.strip() for u in os.getenv("LOCAL_MCP_URLS", "").split(",") if u.strip())
GOOGLE_DRIVE = os.getenv("GOOGLE_DRIVE", "").strip().lower() == "true"  # the login client is also prepared for Drive
MICROSOFT_CLIENT_ID = os.getenv("MICROSOFT_CLIENT_ID", "").strip()
MICROSOFT_CLIENT_SECRET = os.getenv("MICROSOFT_CLIENT_SECRET", "").strip()
MICROSOFT_TENANT_ID = os.getenv("MICROSOFT_TENANT_ID", "").strip()
MICROSOFT_METADATA_URL = "https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration"

DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data"))
FILES_DIR = DATA_DIR / "files"
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://agent:agent@127.0.0.1:5432/agent")

VERSION = os.getenv("APP_VERSION", "dev")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
OTEL_ENDPOINT = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
TRACE_CONTENT = os.getenv("TRACE_CONTENT", "").lower() == "true"  # records prompts and tool data
GRAFANA_URL = os.getenv("GRAFANA_URL", "")
# Replaced with *** in every log line.
SECRETS = [s for s in (GEMINI_API_KEY, SECRET_KEY, os.getenv("POSTGRES_PASSWORD", ""),
                       GOOGLE_CLIENT_SECRET, MICROSOFT_CLIENT_SECRET, GITHUB_CLIENT_SECRET) if len(s) >= 8]

# USD per 1M tokens (input, output), checked 2026-12-23. Update when Google changes prices.
MODELS = {
    "gemini-3.1-flash-lite": {
        "label": "3.1 Flash-Lite（最省）", "price": (0.25, 1.50),
        "levels": ["minimal", "low", "medium", "high"],
    },
    "gemini-3.5-flash-lite": {
        "label": "3.5 Flash-Lite（均衡）", "price": (0.30, 2.50),
        "levels": ["minimal", "low", "medium", "high"],
    },
    "gemini-3.8-flash": {  # doubles to 1.50 / 7.50 on 2027-01-01
        "label": "3.8 Flash（較聰明）", "price": (0.75, 3.75),
        "levels": ["low", "medium", "high"],
    },
}
DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", "gemini-3.1-flash-lite")
# 3.1 Flash-Lite accepts the search tool but silently answers without searching, so this is separate.
SEARCH_MODEL = os.getenv("SEARCH_MODEL", "gemini-3.5-flash-lite")
EMBEDDING_MODEL = "gemini-embedding-2"  # changing it requires re-embedding every document
EMBEDDING_PRICE = 0.20    # USD per 1M tokens
IMAGE_MODEL = os.getenv("IMAGE_MODEL", "gemini-3.1-flash-lite-image")

MAX_STEPS = 10            # model calls per user message
MAX_HISTORY_TURNS = 30    # user turns re-sent to the model; above this, older turns are summarized
MAX_HISTORY_CHARS = 150_000  # same, for conversations with few but very long turns
HISTORY_KEEP = 10         # newest turns that stay word for word after summarizing
HISTORY_KEEP_CHARS = 50_000
HISTORY_DROP = 10         # if summarizing fails, drop old turns in blocks, so the cached prompt prefix survives
SUMMARY_MODEL = os.getenv("SUMMARY_MODEL", "gemini-3.1-flash-lite")
MAX_IMAGES_PER_TURN = 2   # images cost real money
MAX_SEARCHES_PER_TURN = 5  # 5,000 free per month on the paid tier, then $14 per 1,000
RESEARCH_QUESTIONS = 6    # deep research: first round of parallel searches
RESEARCH_FOLLOW_UPS = 3   # and the second round, for gaps
RESEARCH_PAGES = 2        # pages read per question
MAX_UPLOAD = 8 * 1024 * 1024
SANDBOX_IMAGE = os.getenv("SANDBOX_IMAGE", "general-ai-agent-sandbox")
SANDBOX_TIMEOUT = 30
SANDBOX_URL = os.getenv("SANDBOX_URL", "")  # set by compose; empty = call the local Docker CLI
HTTP_CACHE_TTL = 300      # seconds an HTTP plugin response is reused
APPROVAL_TIMEOUT = 12 * 3600  # seconds to wait for a decision; a scheduled run can wait until the morning
MID_CALL_TIMEOUT = 600    # the same for a question from inside a running connector call
MAX_CONNECTOR_TOOLS = 100
MAX_CONNECTOR_RESULT = 40_000  # characters
ALLOWED_HOSTS = ["127.0.0.1", "localhost", urlsplit(PUBLIC_URL).hostname]
