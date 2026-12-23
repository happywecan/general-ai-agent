import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
SECRET_KEY = os.getenv("SECRET_KEY", "").strip()  # encrypts connector credentials at rest
PUBLIC_URL = os.getenv("PUBLIC_URL", "http://localhost:8000").rstrip("/")  # OAuth redirects come back here
DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data"))
FILES_DIR = DATA_DIR / "files"
DB_PATH = DATA_DIR / "agent.db"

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
IMAGE_MODEL = os.getenv("IMAGE_MODEL", "gemini-3.1-flash-lite-image")

MAX_STEPS = 10            # model calls per user message
MAX_HISTORY_TURNS = 30    # user turns re-sent to the model
HISTORY_DROP = 10         # drop old turns in blocks, so the cached prompt prefix survives most turns
MAX_IMAGES_PER_TURN = 2   # images cost real money
MAX_UPLOAD = 8 * 1024 * 1024
SANDBOX_IMAGE = "general-ai-agent-sandbox"
SANDBOX_TIMEOUT = 30
SANDBOX_URL = os.getenv("SANDBOX_URL", "")  # set by compose; empty = call the local Docker CLI
HTTP_CACHE_TTL = 300      # seconds an HTTP plugin response is reused
APPROVAL_TIMEOUT = 600    # seconds to wait for the user's decision
MAX_CONNECTOR_TOOLS = 100
MAX_CONNECTOR_RESULT = 40_000  # characters
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
