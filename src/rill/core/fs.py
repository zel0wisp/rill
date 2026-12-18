"""Cross-platform atomic file helpers shared by kernel and service stores.

On Windows, ``os.replace`` fails with ``PermissionError`` while another process
has the destination open for reading. A short bounded retry makes JSON state
stores safe for concurrent multi-process readers (daemon, worker child, CLI).
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any


def replace_with_retry(src: Path | str, dst: Path | str, *, timeout_s: float = 3.0) -> None:
    """``os.replace`` with bounded retries for transient Windows sharing violations."""
    src_s, dst_s = str(src), str(dst)
    deadline = time.monotonic() + float(timeout_s)
    delay = 0.002
    while True:
        try:
            os.replace(src_s, dst_s)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 1.5, 0.05)


def write_json_atomic(path: Path, data: Any, *, indent: int | None = 2) -> None:
    """Serialize ``data`` to JSON and atomically replace ``path``."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=indent, ensure_ascii=False) + "\n", encoding="utf-8")
        replace_with_retry(tmp, p)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def read_json_strict(path: Path, *, timeout_s: float = 2.0) -> Any:
    """Retry transient sharing violations, preserving missing, corrupt and unreadable state errors."""
    p = Path(path)
    deadline = time.monotonic() + float(timeout_s)
    while True:
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def read_json_retry(path: Path, *, default: Any = None, timeout_s: float = 2.0) -> Any:
    """Return the caller's fallback when optional JSON stays unavailable."""
    try:
        return read_json_strict(path, timeout_s=timeout_s)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return default
