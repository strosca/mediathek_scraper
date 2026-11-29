"""LAN-only access and optional password login."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import secrets

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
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


_networks = [ipaddress.ip_network(n, strict=False) for n in config.allowed_networks]


def client_allowed(host: str | None) -> bool:
    if not _networks:
        return True
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host in ("testclient", "localhost")
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip in n for n in _networks)


class AccessMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        host = request.client.host if request.client else None
        if not client_allowed(host):
            log.warning("Zugriff verweigert für %s", host)
            return PlainTextResponse("Nur im lokalen Netz erreichbar", status_code=403)
        path = request.url.path
        if settings.get("auth_password_hash") and not path.startswith(PUBLIC_PATHS):
            if not request.session.get("auth"):
                if request.headers.get("HX-Request"):
                    return PlainTextResponse("", status_code=401, headers={"HX-Redirect": "/login"})
                return RedirectResponse(f"/login?next={path}", status_code=303)
        return await call_next(request)
