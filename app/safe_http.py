"""HTTP GET for plugins, guarded against SSRF: https only, public IPs only, no redirects,
and the connection is pinned to the IP we checked (prevents DNS rebinding)."""
import asyncio
import ipaddress
import socket
import time
from urllib.parse import quote, urlsplit

import httpx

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


async def _fetch(url: str) -> dict:
    u = check_url(url)
    ip = await resolve(u.hostname)
    target = httpx.URL(url).copy_with(host=ip)
    async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client:
        async with client.stream("GET", target, headers={"Host": u.hostname, "User-Agent": "agent-plugin/0.1"},
                                 extensions={"sni_hostname": u.hostname}) as r:
            body = bytearray()
            async for chunk in r.aiter_bytes():
                body += chunk
                if len(body) > MAX_BODY:
                    break
    return {"status": r.status_code, "content_type": r.headers.get("content-type", ""),
            "body": bytes(body[:MAX_BODY]).decode("utf-8", "replace")[:20_000]}
