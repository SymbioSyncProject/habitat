"""Small, explicit boundary for Habitat's local HTTP and WebSocket controls.

This module contains no FastAPI or device imports so its decisions can be
tested without starting BLE services.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from .capability import capability_matches


_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_WILDCARD_BINDS = frozenset({"0.0.0.0", "::"})


def _hostname(value: str) -> str | None:
    """Extract a lowercase hostname from a Host header or bare bind value."""
    value = (value or "").strip()
    if not value:
        return None
    # A previously parsed IPv6 hostname is bare (``::1``), while an HTTP Host
    # header carrying a port is bracketed (``[::1]:8080``). Preserve the bare
    # address before asking a URL parser to interpret colons as syntax.
    try:
        return str(ipaddress.ip_address(value)).lower()
    except ValueError:
        pass
    try:
        parsed = urlsplit(value if "://" in value else f"//{value}")
        return parsed.hostname.lower() if parsed.hostname else None
    except ValueError:
        return None


def _is_loopback(value: str) -> bool:
    host = _hostname(value)
    if host is None:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_loopback_host(value: str) -> bool:
    """Public loopback predicate for the local browser bootstrap."""
    return _is_loopback(value)


def host_is_allowed(host_header: str, bind_host: str) -> bool:
    """Return whether a request Host belongs to the configured bind boundary.

    A loopback bind accepts loopback spellings only. A specific non-loopback
    bind accepts that address/name plus loopback access. Wildcard binding is an
    explicit request for broader reach, so Host filtering cannot infer the
    intended LAN names and leaves them to the origin/token layer.
    """
    requested = _hostname(host_header)
    bound = _hostname(bind_host)
    if requested is None or bound is None:
        return False
    if bound in _WILDCARD_BINDS:
        return True
    if _is_loopback(bound):
        return _is_loopback(requested)
    return requested == bound or _is_loopback(requested)


def _effective_port(scheme: str, explicit_port: int | None) -> int | None:
    if explicit_port is not None:
        return explicit_port
    if scheme in {"http", "ws"}:
        return 80
    if scheme in {"https", "wss"}:
        return 443
    return None


def origin_matches_host(origin: str, host_header: str, request_scheme: str) -> bool:
    """Return whether a browser Origin names the request's own HTTP origin."""
    try:
        parsed_origin = urlsplit(origin)
        parsed_host = urlsplit(f"//{host_header}")
        origin_host = parsed_origin.hostname.lower() if parsed_origin.hostname else None
        request_host = parsed_host.hostname.lower() if parsed_host.hostname else None
        origin_scheme = parsed_origin.scheme.lower()
        origin_port = parsed_origin.port
        request_port = parsed_host.port
    except ValueError:
        return False

    expected_scheme = {
        "ws": "http",
        "wss": "https",
    }.get(request_scheme.lower(), request_scheme.lower())

    if (
        origin_scheme not in {"http", "https"}
        or origin_scheme != expected_scheme
        or origin_host is None
        or request_host is None
        or origin_host != request_host
    ):
        return False

    return _effective_port(origin_scheme, origin_port) == _effective_port(
        expected_scheme, request_port
    )


def authorize_http(
    *,
    method: str,
    bind_host: str,
    host_header: str,
    origin: str | None,
    request_scheme: str,
    expected_capability: str,
    authorization: str | None = None,
    cookie_capability: str | None = None,
) -> tuple[bool, str]:
    """Authorize an HTTP request and return ``(allowed, reason)``.

    Read-only methods remain available inside the Host boundary. Every
    state-changing request needs the persistent capability, whether it comes
    from a same-origin browser cookie or a programmatic Bearer header.
    """
    if not host_is_allowed(host_header, bind_host):
        return False, "host_not_allowed"
    if method.upper() in _SAFE_METHODS:
        return True, "allowed"
    if origin is not None and not origin_matches_host(
        origin, host_header, request_scheme
    ):
        return False, "origin_not_allowed"
    if not capability_matches(
        expected_capability,
        authorization=authorization,
        cookie_capability=cookie_capability,
    ):
        return False, "capability_required"
    return True, "allowed"


def authorize_websocket(
    *,
    bind_host: str,
    host_header: str,
    origin: str | None,
    request_scheme: str,
    expected_capability: str,
    authorization: str | None = None,
    cookie_capability: str | None = None,
) -> tuple[bool, str]:
    """Authorize a WebSocket handshake before the server accepts it."""
    if not host_is_allowed(host_header, bind_host):
        return False, "host_not_allowed"
    if origin is not None and not origin_matches_host(
        origin, host_header, request_scheme
    ):
        return False, "origin_not_allowed"
    if not capability_matches(
        expected_capability,
        authorization=authorization,
        cookie_capability=cookie_capability,
    ):
        return False, "capability_required"
    return True, "allowed"
