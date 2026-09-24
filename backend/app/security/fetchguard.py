"""Where the backend is allowed to point an outbound fetch.

``/hooks`` is public and unauthenticated. Anything read out of a webhook
body and later handed to an HTTP client is, in effect, a URL chosen by
whoever sent the webhook -- so ``assets.py`` fetching ``data.image_url``
is a server-side request with an attacker-controlled destination unless
something checks it first.

That is SSRF, and the shape of it here is worth being precise about. The
attacker does not get to read the response: the bytes only come back out
through ``GET /api/webhook-events/assets/{id}/file``, which needs a
session, and the download runs in a background task after the webhook
response has already gone out, so there is no status or timing oracle
either. It is blind. What remains is still real -- the request happens,
from inside the Docker network, where ``postgres:5432`` and
``169.254.169.254`` are reachable and the public internet mostly is not.

What this blocks:

* schemes other than http/https -- ``file://``, ``gopher://``
* ports other than 80/443
* hosts resolving to loopback, private, link-local, multicast, reserved
  or unspecified addresses -- every RFC1918 range, ``127.0.0.0/8``, the
  cloud metadata address, and the IPv6 equivalents including v4-mapped
  forms like ``::ffff:169.254.169.254``, which do *not* answer True to
  ``.is_link_local`` and have to be unmapped first
* redirects to any of the above -- the caller follows hops itself and
  re-checks each one, because ``follow_redirects=True`` lets a permitted
  host bounce the client to a blocked one in a single request

What this deliberately does not do is pin the resolved address for the
connection that follows. Between this check and the connect, a hostile
DNS server can answer differently -- classic rebinding. Closing that
means making the connection to an address returned from here, which
needs a custom transport and, for TLS, SNI still pointed at the original
hostname. ``VFUSION_ASSET_HOST_ALLOWLIST`` is the cheaper answer for
anyone who wants it: a host that must match ``*.verkada.com`` cannot be
rebound anywhere useful.

The allow-list is opt-in and empty by default. Verkada serves these
assets from signed URLs whose hostnames are not documented and have
changed before; shipping a guessed list as the default would break asset
capture on every install the guess was wrong about, which is a worse
failure than the one being fixed here.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
from urllib.parse import urlsplit


logger = logging.getLogger(__name__)


ALLOWED_SCHEMES = frozenset({"http", "https"})
ALLOWED_PORTS = frozenset({80, 443})
MAX_REDIRECTS = 5


class BlockedURL(Exception):
    """An outbound URL failed validation. ``reason`` is a stable slug for
    logs and tests; ``str(exc)`` is the sentence a human should read."""

    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        super().__init__(detail)


def _host_allowlist() -> tuple[str, ...]:
    """Comma-separated hostnames. A leading ``.`` or ``*.`` matches any
    subdomain: ``.verkada.com`` allows ``a.b.verkada.com`` and
    ``verkada.com`` itself. Empty (the default) disables the check."""
    raw = os.environ.get("VFUSION_ASSET_HOST_ALLOWLIST", "")
    return tuple(h.strip().lower() for h in raw.split(",") if h.strip())


def _host_allowed(host: str, allowlist: tuple[str, ...]) -> bool:
    host = host.lower().rstrip(".")
    for entry in allowlist:
        if entry.startswith("*."):
            entry = entry[1:]  # "*.x.com" -> ".x.com"
        if entry.startswith("."):
            if host == entry[1:] or host.endswith(entry):
                return True
        elif host == entry:
            return True
    return False


def _unmap(ip: ipaddress.IPv4Address | ipaddress.IPv6Address):
    """Collapse IPv4-mapped and 6to4 IPv6 forms to the v4 address they
    carry. ``::ffff:127.0.0.1`` is loopback in every way that matters to
    a connect() call, but answers False to ``IPv6Address.is_loopback``."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip.sixtofour is not None:
            return ip.sixtofour
    return ip


def _ip_is_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    """Return a reason slug if this address is off-limits, else None."""
    ip = _unmap(ip)
    if ip.is_loopback:
        return "loopback"
    if ip.is_link_local:
        # Covers 169.254.0.0/16, and so the cloud metadata service.
        return "link_local"
    if ip.is_private:
        return "private"
    if ip.is_multicast:
        return "multicast"
    if ip.is_reserved:
        return "reserved"
    if ip.is_unspecified:
        return "unspecified"
    return None


def check_syntax(url: str) -> None:
    """Scheme/port/literal-IP checks that need no DNS.

    Safe to call on the webhook ingest path: a hostile payload cannot
    make this block on a slow resolver, because it never resolves
    anything. A hostname that is not an IP literal passes here and gets
    the real check in :func:`resolve_and_check` at fetch time.
    """
    try:
        parts = urlsplit(url)
    except ValueError as e:
        raise BlockedURL("malformed", f"could not parse URL: {e}") from e

    scheme = (parts.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise BlockedURL(
            "scheme", f"scheme {scheme or '(none)'!r} is not http or https"
        )

    try:
        host = parts.hostname
    except ValueError as e:
        raise BlockedURL("malformed", f"could not parse host: {e}") from e
    if not host:
        raise BlockedURL("no_host", "URL has no host")

    try:
        port = parts.port
    except ValueError as e:
        raise BlockedURL("bad_port", f"could not parse port: {e}") from e
    if port is not None and port not in ALLOWED_PORTS:
        raise BlockedURL("port", f"port {port} is not 80 or 443")

    allowlist = _host_allowlist()
    if allowlist and not _host_allowed(host, allowlist):
        raise BlockedURL(
            "host_not_allowed",
            f"host {host!r} is not in VFUSION_ASSET_HOST_ALLOWLIST",
        )

    # A literal address can be judged now; a name cannot.
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return
    if (reason := _ip_is_blocked(ip)) is not None:
        raise BlockedURL(reason, f"{host} is a {reason.replace('_', '-')} address")


async def resolve_and_check(url: str) -> list[str]:
    """Full check, including DNS. Returns the resolved addresses.

    Every address the host resolves to has to pass -- a name answering
    with one public and one private address is a bypass if only the
    first is checked.
    """
    check_syntax(url)

    host = urlsplit(url).hostname or ""
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        return [host.strip("[]")]  # literal, already judged by check_syntax

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError) as e:
        raise BlockedURL("dns", f"could not resolve {host!r}: {e}") from e

    if not infos:
        raise BlockedURL("dns", f"{host!r} resolved to nothing")

    addrs: list[str] = []
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            raise BlockedURL("dns", f"{host!r} resolved to junk: {addr!r}") from None
        if (reason := _ip_is_blocked(ip)) is not None:
            raise BlockedURL(
                reason,
                f"{host!r} resolves to {addr}, a "
                f"{reason.replace('_', '-')} address",
            )
        addrs.append(addr)
    return addrs
