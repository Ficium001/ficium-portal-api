"""The caller's real address.

The API is only reachable through a Cloudflare Tunnel, so the TCP peer is always the tunnel
and never the person or system calling. Cloudflare names the caller in CF-Connecting-IP and
overwrites any value the caller sends. That header is believed only when
TRUST_CF_CONNECTING_IP is true, which is right only while the tunnel is the sole way in: on a
service that can be reached directly, anyone could write the header themselves.

Everything that records or counts an address asks here: signing evidence, the last use of an
API key, applications, rate limits.
"""
from __future__ import annotations

import ipaddress

from fastapi import Request

from .config import settings


def _address(value: str | None) -> str | None:
    try:
        return str(ipaddress.ip_address((value or "").strip()))
    except ValueError:
        return None


def client_ip(request: Request) -> str | None:
    if settings.trust_cf_connecting_ip:
        real = _address(request.headers.get("cf-connecting-ip"))
        if real:
            return real     # else: another service on the private network, not through Cloudflare
    return _address(request.client.host if request.client else None)


def forwarded_ip(request: Request) -> str | None:
    """The address a proxy of ours says it is calling for (first X-Forwarded-For entry), else
    the caller's own. Anyone can write this header: use it to share a limit out fairly, always
    under a second limit on client_ip(), and never as evidence."""
    return _address(request.headers.get("x-forwarded-for", "").split(",")[0]) or client_ip(request)


def is_public(ip: str | None) -> bool:
    """A real caller, not a proxy: only then does counting per address mean anything."""
    return ip is not None and ipaddress.ip_address(ip).is_global
