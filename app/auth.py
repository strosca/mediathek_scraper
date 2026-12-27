"""Home network check, remote access and password login."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import secrets
import threading
import time

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import PlainTextResponse, RedirectResponse

from . import settings
from .config import config

log = logging.getLogger(__name__)

PUBLIC_PATHS = ("/login", "/static/", "/manifest.webmanifest", "/healthz")


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${h.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, salt, h = stored.split("$")
        calc = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
        return hmac.compare_digest(calc.hex(), h)
    except (ValueError, TypeError):
        return False


def _parse(networks: list[str]) -> list:
    return [ipaddress.ip_network(n, strict=False) for n in networks]


_networks = _parse(config.allowed_networks)
_proxies = _parse(config.trusted_proxies)
_tailscale = ipaddress.ip_network("100.64.0.0/10")  # Tailscale's IPv6 range is part of fc00::/7


def _ip(host: str | None):
    try:
        ip = ipaddress.ip_address((host or "").strip())
    except ValueError:
        return None
    return ip.ipv4_mapped if ip.version == 6 and ip.ipv4_mapped else ip


def _is_proxy(host: str | None) -> bool:
    ip = _ip(host)
    return ip is not None and any(ip in n for n in _proxies)


def client_allowed(host: str | None) -> bool:
    """True for clients from allowed_networks (home network)."""
    if not _networks:
        return True
    ip = _ip(host)
    if ip is None:
        return host in ("testclient", "localhost")
    return any(ip in n for n in _networks)


def client_host(conn: HTTPConnection) -> str | None:
    """Real client address. X-Forwarded-For only counts when it comes from a trusted proxy.

    Forwarded requests whose origin cannot be trusted return None, i.e. they never pass as home network.
    """
    peer = conn.client.host if conn.client else None
    forwarded = conn.headers.getlist("x-forwarded-for")
    if not forwarded:
        return peer
    if not _is_proxy(peer):
        return None
    hops = [h.strip() for h in ",".join(forwarded).split(",")]
    # the rightmost entry was added by our own proxy, everything left of it can be forged by the client
    for hop in reversed(hops):
        if not _is_proxy(hop):
            return hop if _ip(hop) else None
    return hops[0]


def via_tailscale(conn: HTTPConnection) -> bool:
    """Direct connection inside the tailnet.

    Providers use 100.64.0.0/10 for CGNAT as well, so the server's own address has to be from that range too:
    connections forwarded by the router arrive at its LAN address instead.
    """
    if not config.allow_tailscale or "x-forwarded-for" in conn.headers:
        return False
    server = conn.scope.get("server")
    ends = (_ip(conn.client.host if conn.client else None), _ip(server[0] if server else None))
    return all(ip is not None and ip in _tailscale for ip in ends)


def is_https(conn: HTTPConnection) -> bool:
    if conn.url.scheme == "https":
        return True
    peer = conn.client.host if conn.client else None
    return _is_proxy(peer) and conn.headers.get("x-forwarded-proto", "").strip().lower() == "https"


class LoginThrottle:
    """Blocks an address after too many wrong passwords."""

    def __init__(self, limit: int = 5, window: int = 15 * 60, max_keys: int = 10_000):
        self.limit, self.window, self.max_keys = limit, window, max_keys
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(host: str | None) -> str:
        ip = _ip(host)
        if ip is not None and ip.version == 6:  # one line usually owns a whole /64
            return str(ipaddress.ip_network((ip, 64), strict=False))
        return str(ip or host)

    def acquire(self, host: str | None) -> bool:
        """Count an attempt before the password is checked; False = blocked."""
        key, now = self._key(host), time.monotonic()
        with self._lock:
            recent = [t for t in self._fails.pop(key, []) if now - t < self.window]
            allowed = len(recent) < self.limit
            if allowed:
                recent.append(now)
            self._fails[key] = recent
            while len(self._fails) > self.max_keys:
                self._fails.pop(next(iter(self._fails)))
            return allowed

    def reset(self, host: str | None) -> None:
        with self._lock:
            self._fails.pop(self._key(host), None)


login_throttle = LoginThrottle()


class SchemeSessionMiddleware:
    """SessionMiddleware that marks the cookie "Secure" on HTTPS; plain HTTP in the home network keeps working."""

    def __init__(self, app, **kwargs):
        self._http = SessionMiddleware(app, https_only=False, **kwargs)
        self._https = SessionMiddleware(app, https_only=True, **kwargs)

    async def __call__(self, scope, receive, send):
        secure = scope["type"] == "http" and is_https(HTTPConnection(scope))
        await (self._https if secure else self._http)(scope, receive, send)


class AccessMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        host = client_host(request)
        has_password = bool(settings.get("auth_password_hash"))
        if not client_allowed(host) and not via_tailscale(request):
            if not config.remote_access:
                log.warning("Zugriff verweigert für %s", host)
                return PlainTextResponse("Nur im lokalen Netz erreichbar", status_code=403)
            if not has_password:
                log.warning("Zugriff verweigert für %s: kein Passwort gesetzt", host)
                return PlainTextResponse("Zugriff von außerhalb erst möglich, wenn im Heimnetz unter "
                                         "Einstellungen → Zugang ein Passwort gesetzt wurde", status_code=403)
        path = request.url.path
        if has_password and not path.startswith(PUBLIC_PATHS):
            if not request.session.get("auth"):
                if request.headers.get("HX-Request"):
                    return PlainTextResponse("", status_code=401, headers={"HX-Redirect": "/login"})
                return RedirectResponse(f"/login?next={path}", status_code=303)
        return await call_next(request)
