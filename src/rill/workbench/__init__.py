"""Optional local Rill Workbench HTTP/SSE backend (`pip install "rill-agent[ui]"`).

Keeps `fastapi` and `uvicorn` strictly optional: importing `rill.workbench` itself
does not require `[ui]` dependencies until `create_workbench_app()` is invoked.
"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CORS_ORIGINS: tuple[str, ...] = (
    "http://127.0.0.1:5173",
    "http://localhost:5173",
    "http://127.0.0.1:8787",
    "http://localhost:8787",
)


def is_loopback_host(host: str) -> bool:
    """Return True if `host` refers exclusively to a local loopback interface."""
    h = str(host or "").strip().lower()
    if h in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


@dataclass
class WorkbenchConfig:
    host: str = "127.0.0.1"
    port: int = 8787
    auth_token: str | None = None
    static_dir: Path | None = None
    cors_origins: list[str] = field(default_factory=lambda: list(DEFAULT_CORS_ORIGINS))
    sse_heartbeat_s: float = 15.0
    sse_poll_s: float = 0.15


def create_workbench_app(*args, **kwargs):
    """Lazily import FastAPI dependencies and construct the Workbench ASGI app."""
    from rill.workbench.app import create_workbench_app as _create

    return _create(*args, **kwargs)


__all__ = [
    "DEFAULT_CORS_ORIGINS",
    "WorkbenchConfig",
    "create_workbench_app",
    "is_loopback_host",
]
