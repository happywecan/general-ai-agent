"""MCP client: connects the agent to external services (GitHub, Google Drive, any MCP server).

- Protocol and OAuth 2.1 come from the official MCP SDK, nothing here is provider-specific code.
- Credentials are encrypted at rest and never reach the model or the browser.
- Every tool has a policy: allow | ask | block. Only read-only tools of catalog servers start as 'allow'.
- Tool definitions are pinned in our DB. They change only when the user refreshes, and a changed
  tool loses its policy, so a server cannot silently swap a tool that was already approved.
"""
import base64
import hashlib
import json
import logging
import re
import uuid

import httpx2
from cryptography.fernet import Fernet
from mcp import Client
from mcp.client.oauth import (
    BearerAuth,
    FileOAuthStore,
    OAuthApp,
    OAuthError,
    RegisteredClient,
    ServerSettings,
    issuer_hash,
)
from mcp.client.streamable_http import streamable_http_client
from mcp.types import ElicitationCapability, ElicitResult, FormElicitationCapability

from . import approvals, config, db, files, safe_http

log = logging.getLogger(__name__)
DRIVE = "https://www.googleapis.com/auth/drive"
CATALOG = {
    "github": {
        "name": "GitHub", "icon": "github", "url": "https://api.githubcopilot.com/mcp/",
        "description": "讀取 repo 程式碼、issue 與 pull request", "publisher": "GitHub 官方",
        "auth": ["token", "oauth"], "access": True, "private": True, "issuer": "https://github.com/login/oauth",
        "scopes": {"read": ["repo", "read:org"], "write": ["repo", "read:org"]},
        "headers": {"X-MCP-Toolsets": "context,repos,issues,pull_requests"},
        "read_headers": {"X-MCP-Readonly": "true"},
        "token_url": "https://github.com/settings/personal-access-tokens/new",
        "token_help": "建立 Fine-grained token，只勾選要開放的 repo，權限給 Contents、Issues、Pull requests 的 Read-only 即可。",
        "oauth_url": "https://github.com/settings/applications/new",
        "oauth_help": "建立 OAuth App，把下方網址填入 Authorization callback URL。注意：GitHub OAuth 沒有唯讀的 repo 權限，範圍比 token 大。",
    },
    "google_drive": {
        "name": "Google Drive", "icon": "googledrive", "url": "https://drivemcp.googleapis.com/mcp/v1",
        "description": "搜尋與讀取雲端硬碟的檔案", "publisher": "Google 官方",
        "auth": ["oauth"], "access": True, "private": True, "issuer": "https://accounts.google.com",
        "scopes": {"read": [DRIVE + ".readonly"], "write": [DRIVE + ".readonly", DRIVE + ".file"]},
        "params": {"access_type": "offline", "prompt": "consent"},
        "oauth_url": "https://developers.google.com/workspace/drive/api/guides/configure-mcp-server",
        "oauth_help": "在 Google Cloud 啟用 Drive API 與 Drive MCP API，建立 Web application 類型的 OAuth client（勾選 AI-powered agent），把下方網址填入 Authorized redirect URIs，並把自己加入 Test users。",
    },
    "notion": {
        "name": "Notion", "icon": "notion", "url": "https://mcp.notion.com/mcp",
        "description": "搜尋與編輯 Notion 頁面", "publisher": "Notion 官方", "auth": ["oauth_auto"], "private": True,
    },
    "linear": {
        "name": "Linear", "icon": "linear", "url": "https://mcp.linear.app/mcp",
        "description": "查詢與更新 Linear 的 issue 與專案", "publisher": "Linear 官方", "auth": ["oauth_auto"], "private": True,
    },
    "deepwiki": {
        "name": "DeepWiki", "icon": "", "url": "https://mcp.deepwiki.com/mcp",
        "description": "詢問任何公開 GitHub repo 的文件與架構", "publisher": "Devin", "auth": ["none"],
        "read_only_server": True,
    },
    "ms_learn": {
        "name": "Microsoft Learn", "icon": "", "url": "https://learn.microsoft.com/api/mcp",
        "description": "搜尋微軟官方技術文件", "publisher": "Microsoft 官方", "auth": ["none"],
    },
}


class ConnectorError(ValueError):
    pass


# --- storage -------------------------------------------------------------
def _fernet():
    if not config.SECRET_KEY:
        raise ConnectorError("需要在 .env 設定 SECRET_KEY 才能保存憑證（產生方式見 README）")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"connector-secrets" + config.SECRET_KEY.encode()).digest()))


def get(cid):
    return db.one("SELECT * FROM connectors WHERE id=%s", cid)


def rows(uid):
    return db.rows("SELECT * FROM connectors WHERE user_id=%s ORDER BY slug", uid)


def secret(row) -> dict:
    return json.loads(_fernet().decrypt(row["secret"].encode())) if row["secret"] else {}


def entry(row) -> dict:
    return CATALOG.get(row["catalog"], {})


def is_private(row) -> bool:
    return entry(row).get("private", row["catalog"] == "")


def default_policy(row, tool) -> str:
    # Hints from servers outside the catalog are unverified claims, so everything asks first.
    e = entry(row)
    return "allow" if e and (tool["read_only"] or e.get("read_only_server")) else "ask"


def policy(row, tool) -> str:
    return row["policies"].get(tool["name"]) or default_policy(row, tool)


async def public_view(row) -> dict:
    """What the browser may see: no secrets."""
    return {"id": row["id"], "catalog": row["catalog"], "name": row["name"], "url": row["url"], "auth": row["auth"],
            "access": row["access"], "status": await status(row), "icon": entry(row).get("icon", ""),
            "tools": [{"name": t["name"], "title": t["title"], "description": t["description"],
                       "read_only": t["read_only"], "policy": policy(row, t)} for t in row["tools"]]}


def shared_client(catalog) -> dict | None:
    """The OAuth app the administrator registered for everyone. Each user still authorizes their own account."""
    found = {"github": (config.GITHUB_CLIENT_ID, config.GITHUB_CLIENT_SECRET),
             "google_drive": (config.GOOGLE_CLIENT_ID, config.GOOGLE_CLIENT_SECRET) if config.GOOGLE_DRIVE else ("", ""),
             }.get(catalog, ("", ""))
    return {"client_id": found[0], "client_secret": found[1]} if all(found) else None


# --- auth ----------------------------------------------------------------
async def _settings(ctx):
    row = db.one("SELECT * FROM connectors WHERE url=%s AND user_id=%s", ctx.server_url, ctx.user_id)
    if not row or row["auth"] != "oauth":
        return None
    e, s = entry(row), secret(row) or shared_client(row["catalog"])
    if not s:
        raise ConnectorError("the shared OAuth app was removed")
    return ServerSettings(
        client=RegisteredClient(issuer=e["issuer"], client_id=s["client_id"], client_secret=s["client_secret"]),
        issuer=e["issuer"], scopes=e["scopes"][row["access"]], authorization_params=e.get("params", {}))


_app = None


def oauth_app() -> OAuthApp:
    global _app
    if _app is None:
        _fernet()
        _app = OAuthApp("General AI Agent", redirect_uri=config.PUBLIC_URL + "/oauth/{issuer_hash}/callback",
                        store=FileOAuthStore(config.DATA_DIR / "oauth", encryption_key=config.SECRET_KEY),
                        server_settings=_settings, http_client_factory=safe_http.client)
    return _app


def redirect_uri(issuer) -> str:
    return f"{config.PUBLIC_URL}/oauth/{issuer_hash(issuer)}/callback"


def _auth(row):
    if row["auth"] == "none":
        return None
    if row["auth"] == "token":
        return BearerAuth(secret(row)["token"])
    return oauth_app().auth(row["url"], user_id=row["user_id"])


async def status(row) -> str:
    try:
        if row["auth"].startswith("oauth"):
            state = (await _auth(row).status()).state
            return "connected" if state == "authorized" else "needs_auth"
        return "connected"
    except Exception:
        return "needs_auth"


async def authorize(row, session_id) -> str:
    if row["auth"] == "oauth" and not (secret(row) or shared_client(row["catalog"])):
        raise ConnectorError(f"{row['name']} 的 OAuth 設定已被移除，請中斷後重新連接")
    try:
        request = await _auth(row).start_authorization(session_id=session_id, data={"id": row["id"]})
    except OAuthError as e:
        raise ConnectorError(f"無法開始授權：{e.reason}") from None
    if not request.url.startswith("https://"):
        raise ConnectorError("授權網址不是 https，已拒絕")
    return request.url


async def finish(uid, url, session_id):
    result = await oauth_app().finish_authorization(url, user_id=uid, session_id=session_id)
    row = get(result.data["id"])
    if row and row["user_id"] == uid:
        await refresh(row)


# --- MCP calls -----------------------------------------------------------
def _headers(row):
    e = entry(row)
    return {**e.get("headers", {}), **(e.get("read_headers", {}) if row["access"] == "read" else {})}


async def _with_client(row, use, elicit=None):
    kw = {}
    if elicit:
        kw = {"elicitation_callback": elicit,
              "elicitation_capabilities": ElicitationCapability(form=FormElicitationCapability())}
    try:
        async with safe_http.client(config.LOCAL_MCP_URLS, auth=_auth(row), headers=_headers(row),
                                    timeout=httpx2.Timeout(30, read=120)) as http:
            async with Client(streamable_http_client(row["url"], http_client=http), **kw) as client:
                return await use(client)
    except BaseExceptionGroup as group:  # the transport's task group may wrap the real error
        error = group
        while isinstance(error, BaseExceptionGroup):
            error = error.exceptions[0]
        raise error from None


async def _list(client):
    tools, cursor = [], None
    for _ in range(20):
        page = await client.list_tools(cursor=cursor)
        tools += page.tools
        cursor = page.next_cursor
        if not cursor:
            break
    return tools


async def refresh(row) -> dict:
    try:
        found = await _with_client(row, _list)
    except OAuthError as e:
        raise ConnectorError(f"{row['name']} 不接受這組憑證，請確認是否正確或已過期（{e.reason}）") from None
    except Exception as e:
        raise ConnectorError(f"無法連線到 MCP server：{type(e).__name__}: {str(e)[:200]}") from None
    old = {t["name"]: t for t in row["tools"]}
    tools = []
    for t in found[:config.MAX_CONNECTOR_TOOLS]:
        schema = t.input_schema if len(json.dumps(t.input_schema)) < 20_000 else {"type": "object"}
        tools.append({"name": t.name, "title": t.title or (t.annotations and t.annotations.title) or t.name,
                      "description": (t.description or t.name)[:2000], "schema": schema,
                      "read_only": bool(t.annotations and t.annotations.read_only_hint)})
    policies = {t["name"]: row["policies"][t["name"]] for t in tools
                if t["name"] in row["policies"] and old.get(t["name"]) == t}
    db.run("UPDATE connectors SET tools=%s, policies=%s WHERE id=%s", db.dumps(tools),
           db.dumps(policies), row["id"])
    return get(row["id"])


async def create(uid, catalog, auth, access="read", name="", url="", token="", client_id="", client_secret="") -> dict:
    e = CATALOG.get(catalog)
    if catalog and not e:
        raise ConnectorError("未知的連接器")
    if e:
        name, url, allowed = e["name"], e["url"], e["auth"]
        access = access if e.get("access") else "write"
    else:
        name, url, allowed, access = name.strip()[:40], url.strip(), ["none", "token", "oauth_auto"], "write"
        try:
            if url not in config.LOCAL_MCP_URLS:
                safe_http.check_url(url)
        except safe_http.BlockedURL:
            raise ConnectorError("網址必須是 https://，且使用 443 port（本機服務需由管理者加入 LOCAL_MCP_URLS）") from None
        if not name:
            raise ConnectorError("請輸入名稱")
    if auth not in allowed:
        raise ConnectorError("不支援的登入方式")
    data = {}
    if auth == "token":
        data = {"token": token.strip()}
    elif auth == "oauth":
        data = {"client_id": client_id.strip(), "client_secret": client_secret.strip()}
        if not any(data.values()) and shared_client(catalog):
            data = {}  # looked up when needed, so a rotated secret works at once
    if not all(data.values()):
        raise ConnectorError("請填寫憑證")
    if auth != "none":
        _fernet()
    if db.one("SELECT 1 FROM connectors WHERE url=%s AND user_id=%s", url, uid):
        raise ConnectorError("已經加入過這個連接器")
    taken = {r["slug"] for r in rows(uid)}
    base = catalog or re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:16] or "mcp"
    slug, n = base, 1
    while slug in taken or (not catalog and slug in CATALOG):
        n += 1
        slug = f"{base}{n}"
    cid = uuid.uuid4().hex
    db.run("INSERT INTO connectors (id, user_id, catalog, slug, name, url, auth, access, secret) "
           "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)", cid, uid, catalog, slug, name, url, auth, access,
           _fernet().encrypt(json.dumps(data).encode()).decode() if data else "")
    if auth in ("none", "token"):  # verify now; do not keep a connector that never worked
        try:
            await refresh(get(cid))
        except ConnectorError:
            db.run("DELETE FROM connectors WHERE id=%s", cid)
            raise
    return get(cid)


async def remove(row):
    if row["auth"].startswith("oauth"):
        try:
            await _auth(row).delete_tokens()  # also revokes them at the provider
        except Exception:
            log.warning("token_revoke_failed", exc_info=True, extra={"connector": row["slug"]})  # still remove our copy
    db.run("DELETE FROM connectors WHERE id=%s", row["id"])


def set_policy(row, names, value):
    known = {t["name"] for t in row["tools"]}
    db.run("UPDATE connectors SET policies=%s WHERE id=%s",
           json.dumps({**row["policies"], **{n: value for n in names if n in known}}), row["id"])


# --- used by the agent ---------------------------------------------------
def function_name(slug, tool) -> str:
    name = f"{slug}__{re.sub(r'[^A-Za-z0-9_]', '_', tool)}"
    return name if len(name) <= 64 else name[:55] + "_" + hashlib.sha256(tool.encode()).hexdigest()[:8]


def active(uid, ids) -> dict:
    """{function name: (row, tool)} for the connectors switched on in this chat."""
    return {function_name(r["slug"], t["name"]): (r, t)
            for r in rows(uid) if r["id"] in ids for t in r["tools"] if policy(r, t) != "block"}


def prompt(uid, ids) -> str:
    on = [r["name"] for r in rows(uid) if r["id"] in ids and r["tools"]]
    off = [e["name"] for e in CATALOG.values() if e["name"] not in on]
    return (f"\nConnected services: {', '.join(on) or 'none'}. Their tools are named <service>__<tool>.\n"
            f"Available but not connected or switched off: {', '.join(off)}. If one is needed, tell the user to open "
            "連接器 (Connectors) in the sidebar and connect it, or switch it on with the + button. Never build a "
            "plugin for something that needs a login and never ask for tokens or passwords in chat.\n")


def _convert(result, cid) -> tuple[dict, list[str]]:
    texts, saved = [], []
    for block in result.content:
        resource = getattr(block, "resource", None)
        data = getattr(block, "data", None) or getattr(resource, "blob", None)
        if (text := getattr(block, "text", None) or getattr(resource, "text", None)) is not None:
            texts.append(text)
        elif data:
            mime = getattr(block, "mime_type", None) or getattr(resource, "mime_type", None) or ""
            ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "application/pdf": "pdf"}.get(mime, "bin")
            try:
                saved.append(files.save(cid, f"connector_{uuid.uuid4().hex[:8]}.{ext}", base64.b64decode(data)))
            except ValueError as e:
                texts.append(f"[file not saved: {e}]")
        elif uri := getattr(block, "uri", None):
            texts.append(f"[link] {uri}")
    text = "\n".join(texts)
    if not text and result.structured_content is not None:
        text = json.dumps(result.structured_content, ensure_ascii=False)
    if len(text) > config.MAX_CONNECTOR_RESULT:
        text = text[:config.MAX_CONNECTOR_RESULT] + "\n...[truncated: ask for a smaller part]"
    out = {"error" if result.is_error else "content": text}
    return ({**out, "saved_files": saved} if saved else out), saved


async def call(ctx, row, tool, args) -> tuple[dict, dict]:
    # Read the policy again: the user may have changed or removed it since the prompt was built.
    row = get(row["id"])
    if not row or row["user_id"] != ctx.user_id or tool not in row["tools"] or policy(row, tool) == "block":
        raise ConnectorError("this tool is no longer available")
    label = {"name": row["name"], "icon": entry(row).get("icon", ""), "title": tool["title"], "private": is_private(row)}
    if policy(row, tool) == "ask":
        answer = await approvals.ask(ctx, connector=label, name=tool["name"], args=args,
                                     read_only=tool["read_only"], can_always=True)
        if answer["decision"] == "deny":
            return {"error": "The user declined this action. Do not retry it; ask what they want instead."}, \
                   {"ok": False, "connector": label, "declined": True}
        if answer["decision"] == "always":
            set_policy(get(row["id"]), [tool["name"]], "allow")

    async def elicit(_, params):
        answer = await approvals.ask(ctx, resumable=False, connector=label, name=tool["name"], message=params.message[:2000],
                                     schema=params.requested_schema)
        if answer["decision"] == "deny":
            return ElicitResult(action="decline")
        return ElicitResult(action="accept", content=answer.get("content") or {})

    try:
        result = await _with_client(row, lambda c: c.call_tool(tool["name"], args), elicit)
    except OAuthError:
        return {"error": f"{row['name']} needs to be reconnected. Tell the user to open 連接器 and reconnect it."}, \
               {"ok": False, "connector": label}
    out, saved = _convert(result, ctx.cid)
    return out, {"ok": not result.is_error, "connector": label, "files": saved}
