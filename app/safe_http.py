"""Outbound HTTP for plugins and connectors, guarded against SSRF: https only, public IPs only,
and the connection is pinned to the IP we checked (prevents DNS rebinding).
The one exception is exact URLs the administrator lists in LOCAL_MCP_URLS, and only for connectors."""
import asyncio
import ipaddress
import socket
import time
from urllib.parse import quote, urlsplit

import httpx2

from . import config

MAX_BODY = 200_000
_cache: dict[str, tuple[float, dict]] = {}


class BlockedURL(ValueError):
    pass


def check_url(url: str):
    u = urlsplit(url)
    try:
        port = u.port
    except ValueError:
        raise BlockedURL("invalid port") from None
    if u.scheme != "https" or not u.hostname or u.username or u.password or port not in (None, 443):
        raise BlockedURL("only plain https:// URLs on port 443 are allowed")
    return u


def is_public(ip: str) -> bool:
    a = ipaddress.ip_address(ip)
    embedded = getattr(a, "ipv4_mapped", None) or getattr(a, "sixtofour", None)
    if embedded:
        a = embedded
    return a.is_global and not a.is_multicast and a not in ipaddress.ip_network("64:ff9b::/96")


async def resolve(host: str) -> str:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise BlockedURL(f"cannot resolve {host}") from None
    ips = [i[4][0] for i in infos]
    if not ips or not all(is_public(ip) for ip in ips):
        raise BlockedURL(f"{host} resolves to a non-public address")
    return next((ip for ip in ips if ":" not in ip), ips[0])


def fill(template: str, args: dict) -> str:
    """Arguments are percent-encoded, so they cannot change the host or path structure."""
    out = template
    for k, v in args.items():
        if str(v) in (".", ".."):
            raise BlockedURL("path traversal is not allowed")
        out = out.replace("{" + k + "}", quote(str(v), safe=""))
    return out


async def get(url: str) -> dict:
    """Successful responses are cached briefly: agents often repeat the same lookup."""
    now = time.monotonic()
    hit = _cache.get(url)
    if hit and now - hit[0] < config.HTTP_CACHE_TTL:
        return {**hit[1], "cached": True}
    result = await _fetch(url)
    if result["status"] == 200:
        if len(_cache) >= 200:
            _cache.pop(next(iter(_cache)))
        _cache.pop(url, None)
        _cache[url] = (now, result)
    return result


class GuardedTransport(httpx2.AsyncHTTPTransport):
    """Checks every request, including redirects and OAuth discovery, whose URLs a remote server chooses."""

    def __init__(self, trusted=frozenset()):
        super().__init__()
        self._trusted = trusted

    async def handle_async_request(self, request):
        if str(request.url) in self._trusted:  # the whole URL must match: not another port, path or query
            return await super().handle_async_request(request)
        host = check_url(str(request.url)).hostname
        pinned = httpx2.Request(request.method, request.url.copy_with(host=await resolve(host)),
                                headers=request.headers, stream=request.stream,
                                extensions={**request.extensions, "sni_hostname": host})
        return await super().handle_async_request(pinned)


def client(trusted=frozenset(), **kw) -> httpx2.AsyncClient:
    kw.setdefault("timeout", 20)
    return httpx2.AsyncClient(transport=GuardedTransport(trusted), trust_env=False, **kw)


async def _fetch(url: str) -> dict:
    async with client(headers={"User-Agent": "agent-plugin/0.1"}) as http:
        async with http.stream("GET", url) as r:
            body = bytearray()
            async for chunk in r.aiter_bytes():
                body += chunk
                if len(body) > MAX_BODY:
                    break
    return {"status": r.status_code, "content_type": r.headers.get("content-type", ""),
            "body": bytes(body[:MAX_BODY]).decode("utf-8", "replace")[:20_000]}
