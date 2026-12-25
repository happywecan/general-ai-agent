"""Login with Google and Microsoft (OpenID Connect). Authlib does the protocol: PKCE, state, nonce, signature,
issuer and audience. This module decides who may enter and keeps the sessions.

Without a configured provider the app has one user, 'local', and must stay on this machine.
Logging in proves who someone is. It gives no access to their Drive or mail: that is what connectors are for.
"""
import hashlib
import logging
import re
import secrets
from typing import Annotated
from urllib.parse import urlsplit

from authlib.integrations.starlette_client import OAuth
from fastapi import Depends, Request

from . import config, db

log = logging.getLogger(__name__)
LOCAL = "local"
SESSION_DAYS = 7  # then the provider is asked again, which locks out people who left the company
PUBLIC_API = {"/api/health", "/api/login-options"}
PERSONAL_ACCOUNTS = "9188040d-6c67-4c5b-b112-36a304b66dad"  # the tenant every personal Microsoft account is in
_oauth: OAuth | None = None


class LoginRefused(Exception):
    """The message is a code the login page can explain."""


def providers() -> dict[str, dict]:
    out = {}
    if config.GOOGLE_CLIENT_ID:
        out["google"] = {"label": "Google", "client_id": config.GOOGLE_CLIENT_ID,
                         "client_secret": config.GOOGLE_CLIENT_SECRET, "metadata": config.GOOGLE_METADATA_URL}
    if config.MICROSOFT_CLIENT_ID:
        out["microsoft"] = {"label": "Microsoft", "client_id": config.MICROSOFT_CLIENT_ID,
                            "client_secret": config.MICROSOFT_CLIENT_SECRET,
                            "metadata": config.MICROSOFT_METADATA_URL.format(tenant=config.MICROSOFT_TENANT_ID)}
    return out


def enabled() -> bool:
    return bool(providers())


def setup():
    """Refuses to start with a configuration that would let strangers in."""
    global _oauth
    _oauth = OAuth()
    found = providers()
    if not found:
        if urlsplit(config.PUBLIC_URL).hostname not in ("localhost", "127.0.0.1"):
            raise RuntimeError("PUBLIC_URL is not this machine: configure Google or Microsoft login first")
        return
    if not config.SECRET_KEY:
        raise RuntimeError("login needs SECRET_KEY")
    if "google" in found and not (config.GOOGLE_ALLOWED_DOMAINS or config.GOOGLE_ALLOWED_EMAILS):
        raise RuntimeError("Google login needs GOOGLE_ALLOWED_DOMAINS or GOOGLE_ALLOWED_EMAILS, or anyone could enter")
    tenant = config.MICROSOFT_TENANT_ID.lower()
    if "microsoft" in found and (not re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", tenant)
                                 or tenant == PERSONAL_ACCOUNTS):  # "common" and the like would let anyone in
        raise RuntimeError("Microsoft login needs MICROSOFT_TENANT_ID: the Directory (tenant) ID of your organization")
    for name, p in found.items():
        if not p["client_secret"]:
            raise RuntimeError(f"{name} login needs a client secret")
        _oauth.register(name, client_id=p["client_id"], client_secret=p["client_secret"],
                        server_metadata_url=p["metadata"],
                        client_kwargs={"scope": "openid email profile", "code_challenge_method": "S256"})


def client(provider):
    if provider not in providers():
        raise LoginRefused("unknown_provider")
    return _oauth.create_client(provider)


def redirect_uri(provider) -> str:
    return f"{config.PUBLIC_URL}/auth/{provider}/callback"


def check_allowed(provider, claims):
    """Microsoft: the issuer of one tenant is the check. Google: signed 'hd' claim or a verified address."""
    if provider != "google":
        return
    domain = str(claims.get("hd") or "").lower()
    email = str(claims.get("email") or "").lower() if claims.get("email_verified") is True else ""
    if domain not in config.GOOGLE_ALLOWED_DOMAINS and email not in config.GOOGLE_ALLOWED_EMAILS:
        raise LoginRefused("not_allowed")


async def finish(provider, request: Request) -> dict:
    """Returns the verified claims of the callback request."""
    token = await client(provider).authorize_access_token(request)
    claims = token.get("userinfo")
    if not claims or not claims.get("sub") or not claims.get("iss"):  # Authlib skips validation without an id_token
        raise LoginRefused("failed")
    check_allowed(provider, claims)
    return claims


def user_for(provider, claims, link_to=None) -> str:
    """Finds or creates the user behind a verified login. link_to: a signed-in user adding a second login."""
    issuer, subject = claims["iss"], claims["sub"]
    email, name = str(claims.get("email") or ""), str(claims.get("name") or claims.get("email") or "")[:200]
    with db.connection() as c:
        c.execute("SELECT pg_advisory_xact_lock(727002)")  # two first logins at once must not both become 'local'
        known = c.execute("SELECT user_id FROM identities WHERE issuer=%s AND subject=%s", (issuer, subject)).fetchone()
        if known:
            uid = known["user_id"]
            if link_to and uid != link_to:
                raise LoginRefused("already_linked")
        else:
            if link_to:
                uid = link_to
            elif not c.execute("SELECT 1 FROM identities LIMIT 1").fetchone():
                uid = LOCAL
            else:
                uid = secrets.token_hex(16)
                c.execute("INSERT INTO users (id) VALUES (%s)", (uid,))
            c.execute("INSERT INTO identities (issuer, subject, provider, email, user_id) VALUES (%s, %s, %s, %s, %s)",
                      (issuer, subject, provider, email, uid))
            log.info("identity_added", extra={"provider": provider, "user_id": uid})
        if not link_to:
            c.execute("UPDATE users SET name=%s, email=%s, last_login=now() WHERE id=%s", (name, email, uid))
    return uid


# --- sessions ------------------------------------------------------------
def cookie_name() -> str:
    return "__Host-session" if config.PUBLIC_URL.startswith("https://") else "session"


def _hash(token) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def open_session(uid) -> str:
    token = secrets.token_urlsafe(32)
    db.run("DELETE FROM sessions WHERE expires < now()")
    db.run("INSERT INTO sessions (token_hash, user_id, expires) VALUES (%s, %s, now() + %s * interval '1 day')",
           _hash(token), uid, SESSION_DAYS)
    return token


def close_session(request: Request):
    db.run("DELETE FROM sessions WHERE token_hash=%s", _hash(request.cookies.get(cookie_name(), "")))


def user_of(request: Request) -> str | None:
    if not enabled():
        return LOCAL
    token = request.cookies.get(cookie_name())
    found = token and db.one("SELECT user_id FROM sessions WHERE token_hash=%s AND expires > now()", _hash(token))
    return found["user_id"] if found else None


def current_user(request: Request) -> str:
    return request.state.user_id  # set by the middleware, which answers 401 to everyone else


Me = Annotated[str, Depends(current_user)]
