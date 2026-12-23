# =============================================================================
# ficium-portal-api — SSRF guard for outbound webhooks
#
# Institutions register their own webhook URLs. Without validation, a
# malicious (or compromised) institution could point a webhook at an
# internal address and turn our server into an SSRF proxy — e.g.:
#   http://169.254.169.254/latest/meta-data/   (cloud metadata / creds)
#   http://localhost:6379                       (internal Redis)
#   http://10.x / 192.168.x / 172.16.x          (internal network)
#
# validate_webhook_url() is called at registration (reject early). public_target() is
# called for every send and gives the checked address itself to connect to, so the name
# cannot lead somewhere else between the check and the connection (DNS rebinding).
# =============================================================================

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urlparse, urlunparse


class WebhookUrlError(ValueError):
    """Raised when a webhook URL is not a safe, public HTTPS endpoint."""


# Extra hostnames that must never be targets regardless of resolution.
_BLOCKED_HOSTNAMES = {
    "localhost",
    "metadata.google.internal",
    "metadata",
}


def _is_public_ip(ip_str: str) -> bool:
    """True only for globally-routable public unicast addresses."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    # Reject loopback, private, link-local (incl. 169.254.169.254 metadata),
    # multicast, reserved, unspecified. is_global covers most; we add explicit
    # checks so intent is obvious and future-proof.
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False
    return ip.is_global


def _public_addresses(host: str) -> list[str]:
    """Every address `host` stands for, IPv4 first. Refused if any of them is not public: a
    name is only safe if every address it could lead to is."""
    if host.lower() in _BLOCKED_HOSTNAMES:
        raise WebhookUrlError("this host is not permitted.")
    try:
        addresses = {str(ipaddress.ip_address(host))}
    except ValueError:
        try:
            addresses = {str(info[4][0]) for info in socket.getaddrinfo(host, None)}
        except (OSError, UnicodeError) as e:
            raise WebhookUrlError(f"the host {host} does not resolve.") from e
    if not addresses or not all(_is_public_ip(a) for a in addresses):
        raise WebhookUrlError("the address is not public.")
    return sorted(addresses, key=lambda a: (":" in a, a))


def _host_of(url: str, require_https: bool) -> str:
    try:
        parsed = urlparse(url)
        _ = parsed.port     # raises on a bad one
    except ValueError as e:
        raise WebhookUrlError("this is not a valid URL.") from e
    scheme = (parsed.scheme or "").lower()
    if require_https and scheme != "https":
        raise WebhookUrlError("the URL must start with https://.")
    if scheme not in ("http", "https"):
        raise WebhookUrlError("the URL must be http(s).")
    if not parsed.hostname:
        raise WebhookUrlError("the URL has no host.")
    if parsed.username or parsed.password:
        raise WebhookUrlError("the URL must not contain a user name or password.")
    return parsed.hostname


def validate_webhook_url(url: str, *, require_https: bool = True) -> None:
    """Raise WebhookUrlError unless `url` is a public endpoint. Looks the name up."""
    _public_addresses(_host_of(url, require_https))


@dataclass(frozen=True)
class Target:
    url: str        # the endpoint with its host replaced by the address that was checked
    host: str       # what the Host header must say
    hostname: str   # what the TLS certificate must be for


def public_target(url: str) -> Target:
    """Where to connect for `url`: an address that was just checked. Connecting by name instead
    would look it up a second time, and a hostile name server could answer differently then."""
    hostname = _host_of(url, True)
    address = _public_addresses(hostname)[0]
    parsed = urlparse(url)
    literal = f"[{address}]" if ":" in address else address
    port = f":{parsed.port}" if parsed.port else ""
    host = f"[{hostname}]" if ":" in hostname else hostname
    return Target(urlunparse(parsed._replace(netloc=literal + port)), host + port, hostname)
