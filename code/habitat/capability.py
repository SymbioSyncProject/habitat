"""Persistent local capability used by Habitat's control boundary.

The token lives under the ignored runtime data directory.  It is deliberately
kept out of URLs, logs, and tracked configuration.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path


COOKIE_NAME = "habitat_capability"
_MIN_TOKEN_LENGTH = 32


def _read_valid_token(path: Path) -> str:
    token = path.read_text(encoding="utf-8").strip()
    if len(token) < _MIN_TOKEN_LENGTH or any(char.isspace() for char in token):
        raise RuntimeError(
            f"invalid Habitat capability file at {path}; "
            "remove it and restart Habitat to generate a replacement"
        )
    return token


def load_or_create_capability(path: Path) -> str:
    """Load a capability, creating it once with restrictive permissions.

    ``O_EXCL`` keeps two simultaneous startup attempts from silently replacing
    one another's token.  The winner writes the file; the loser reads it.
    """
    path = Path(path)
    if path.exists():
        return _read_valid_token(path)

    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        descriptor = os.open(path, flags, 0o600)
    except FileExistsError:
        return _read_valid_token(path)

    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(token + "\n")
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise

    try:
        path.chmod(0o600)
    except OSError:
        # Windows removable/non-POSIX filesystems may not expose chmod
        # semantics. The data directory remains ignored and local either way.
        pass
    return token


def presented_capability(
    authorization: str | None,
    cookie_capability: str | None,
) -> str:
    """Extract a bearer capability, falling back to the HTTP-only UI cookie."""
    header = (authorization or "").strip()
    scheme, separator, value = header.partition(" ")
    if separator and scheme.lower() == "bearer" and value.strip():
        return value.strip()
    return (cookie_capability or "").strip()


def capability_matches(
    expected: str,
    *,
    authorization: str | None = None,
    cookie_capability: str | None = None,
) -> bool:
    """Compare a presented capability without leaking prefix information."""
    presented = presented_capability(authorization, cookie_capability)
    if not expected or not presented:
        return False
    return secrets.compare_digest(expected, presented)
