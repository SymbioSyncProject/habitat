"""
habitat — run with: python -m habitat

Private habitat supporting truthful interface:
connection <-> understanding.
"""

import argparse
import json
import os
import socket
import sys
import webbrowser
import threading
from urllib.request import urlopen

from . import __version__


def _display_url(host: str, port: int) -> str:
    if host == "0.0.0.0":
        return f"http://127.0.0.1:{port}"
    return f"http://{host}:{port}"


def _connect_host(host: str) -> str:
    if host == "0.0.0.0":
        return "127.0.0.1"
    return host


def _port_accepts_connections(host: str, port: int, timeout: float = 0.5) -> bool:
    """Return True when something already accepts TCP connections on host:port."""
    try:
        with socket.create_connection((_connect_host(host), port), timeout=timeout):
            return True
    except OSError:
        return False


def _existing_symbiosync_status(url: str, timeout: float = 2.0) -> dict | None:
    """Return /api/status JSON if the occupied port is an existing SymbioSync."""
    try:
        with urlopen(f"{url}/api/status", timeout=timeout) as response:
            if response.status != 200:
                return None
            payload = response.read(1024 * 1024).decode("utf-8")
            data = json.loads(payload)
            if isinstance(data, dict) and "devices" in data and "remembered" in data:
                return data
    except Exception:
        return None
    return None


def main():
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    parser = argparse.ArgumentParser(
        prog="habitat",
        description="habitat — a private, local-only space for truthful interface (a SymbioSync project)",
    )
    parser.add_argument(
        "--host", default="127.0.0.1",
        help="Bind address (default: 127.0.0.1 for local-only access)",
    )
    parser.add_argument(
        "--port", type=int, default=8080,
        help="HTTP port (default: 8080)",
    )
    parser.add_argument(
        "--no-browser", action="store_true",
        help="Don't auto-open browser on startup",
    )
    parser.add_argument(
        "--version", action="version", version=f"habitat {__version__}",
    )
    args = parser.parse_args()

    url = _display_url(args.host, args.port)

    print(f"habitat v{__version__}")
    print("a private space for truthful interface:")
    print("connection <-> understanding")
    print()

    if _port_accepts_connections(args.host, args.port):
        existing = _existing_symbiosync_status(url)
        if existing is not None:
            connected_count = len(existing.get("devices") or {})
            remembered_count = len(existing.get("remembered") or {})
            print(f"port {args.port} is already in use by a reachable habitat server.")
            print(f"opening the existing server at {url}")
            print(f"current status: {connected_count} connected, {remembered_count} remembered.")
            if not args.no_browser:
                webbrowser.open(url)
            return 0

        print(f"port {args.port} is already in use, but habitat did not answer at {url}.")
        print("another process may be holding the port, or an old habitat process may be wedged.")
        print("run stop.bat, close the old server window, or choose another port with --port.")
        return 1

    # Lazy import so --help and already-running checks stay fast and side-effect-light.
    import uvicorn
    from .server import app, set_config

    set_config(host=args.host, port=args.port)

    print(f"starting on {url}")
    print("press Ctrl+C to stop\n")

    if not args.no_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()

    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level="warning",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
