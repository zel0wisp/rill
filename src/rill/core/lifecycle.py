"""Formal Task Lifecycle state machine and atomic state store (L1 Core).

Provides a single canonical lifecycle model shared by `rill run`, `rill campaign`,
the application service layer, and the upcoming Workbench UI:

    pending -> running -> settling -> completed
                       -> waiting_approval -> running
                       -> paused -> running
                       -> blocked / failed / stopped

Terminal or paused states (`paused`, `waiting_approval`, `stopped`, `failed`, `blocked`)
may transition back to `running` via an explicit resume action.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from rill.core.events import _cross_process_file_lock

TASK_STATUSES: tuple[str, ...] = (
    "idle",
    "pending",
    "running",
    "settling",
    "waiting_approval",
    "paused",
    "completed",
    "blocked",
    "failed",
    "stopped",
)

TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "blocked", "failed", "stopped"})

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "idle": frozenset({"running", "stopped"}),
    "pending": frozenset({"paused", "running", "failed", "stopped"}),
    "running": frozenset({"idle", "settling", "waiting_approval", "paused", "completed", "blocked", "failed", "stopped"}),
    "settling": frozenset({"idle", "completed", "blocked", "failed", "stopped", "paused", "waiting_approval"}),
    "waiting_approval": frozenset({"completed", "running", "paused", "blocked", "stopped", "failed"}),
    "paused": frozenset({"pending", "running", "stopped", "failed"}),
    "blocked": frozenset({"pending", "running", "paused", "stopped"}),
    "failed": frozenset({"pending", "running", "stopped"}),
    "stopped": frozenset({"pending", "running"}),
    "completed": frozenset(),
}


class InvalidTransitionError(ValueError):
    """Raised when an illegal task lifecycle transition is attempted."""


@dataclass
class TaskRecord:
    task_id: str
    kind: str  # "run" | "campaign"
    title: str
    objective: str
    workdir: str
    session_dir: str
    profile: str = "security"
    mode: str = "audit"
    provider_alias: str = ""
    model_id: str = ""
    sandbox: str = "local"
    airgap: bool = False
    max_cost_usd: float | None = None
    status: str = "pending"
    status_reason: str = ""
    created_at: float = field(default_factory=lambda: round(time.time(), 3))
    updated_at: float = field(default_factory=lambda: round(time.time(), 3))
    started_at: float | None = None
    ended_at: float | None = None
    transitions: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    interaction_mode: str | None = None
    source_chat_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskRecord":
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        return cls(**known)


def new_task_id(prefix: str = "task") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


class TaskLifecycleStore:
    """Thread-safe, atomically persisted lifecycle state for a single task (`task_state.json`)."""

    _path_locks: dict[str, threading.Lock] = {}
    _locks_guard = threading.Lock()

    def __init__(self, path: Path, initial: TaskRecord | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = self._get_lock(self.path)
        if initial is not None and not self.path.exists():
            with self._lock:
                if not self.path.exists():
                    self._write(initial.to_dict())

    @classmethod
    def _get_lock(cls, path: Path) -> threading.Lock:
        key = str(path.resolve())
        with cls._locks_guard:
            if key not in cls._path_locks:
                cls._path_locks[key] = threading.Lock()
            return cls._path_locks[key]

    def _read(self) -> dict[str, Any]:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _write(self, data: dict[str, Any]) -> None:
        data["updated_at"] = round(time.time(), 3)
        tmp = self.path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def load(self) -> TaskRecord:
        with self._lock:
            return TaskRecord.from_dict(self._read())

    def transition(
        self,
        target: str,
        *,
        reason: str = "",
        summary_update: dict[str, Any] | None = None,
        allow_noop: bool = True,
        expected: str | None = None,
        allow_reopen: bool = False,
    ) -> tuple[TaskRecord, str]:
        """Atomically transition status, returning `(updated_record, previous_status)`."""
        if target not in TASK_STATUSES:
            raise ValueError(f"Unknown task status {target!r}; expected one of {TASK_STATUSES}")
        with self._lock, _cross_process_file_lock(self.path.with_suffix(".lock")):
            data = self._read()
            prev = str(data.get("status") or "pending")
            now_ts = round(time.time(), 3)
            if expected is not None and prev != expected:
                raise InvalidTransitionError(f"Expected {expected}, found {prev}")
            if prev == target:
                if not allow_noop:
                    raise InvalidTransitionError(f"Task {data.get('task_id')} is already in status {target!r}")
                if reason:
                    data["status_reason"] = reason
                if summary_update:
                    data.setdefault("summary", {}).update(summary_update)
                self._write(data)
                return TaskRecord.from_dict(data), prev

            allowed = ALLOWED_TRANSITIONS.get(prev, frozenset())
            if target not in allowed and not (allow_reopen and prev == "completed" and target == "running"):
                raise InvalidTransitionError(
                    f"Illegal lifecycle transition for {data.get('task_id')}: {prev!r} -> {target!r}"
                )

            data["status"] = target
            data["status_reason"] = reason
            if target == "running" and data.get("started_at") is None:
                data["started_at"] = now_ts
            if target in TERMINAL_STATUSES:
                data["ended_at"] = now_ts
            elif target == "running":
                data["ended_at"] = None
            data.setdefault("transitions", []).append({
                "ts": now_ts,
                "from": prev,
                "to": target,
                "reason": reason,
            })
            if summary_update:
                data.setdefault("summary", {}).update(summary_update)
            self._write(data)
            return TaskRecord.from_dict(data), prev

    def update_summary(self, patch: dict[str, Any]) -> TaskRecord:
        with self._lock, _cross_process_file_lock(self.path.with_suffix(".lock")):
            data = self._read()
            data.setdefault("summary", {}).update(patch)
            self._write(data)
            return TaskRecord.from_dict(data)

    def update_fields(
        self,
        *,
        objective: str | None = None,
        title: str | None = None,
        status_reason: str | None = None,
        summary_update: dict[str, Any] | None = None,
    ) -> TaskRecord:
        """Atomically update mutable task metadata (e.g., after Goal approval/revision)."""
        with self._lock, _cross_process_file_lock(self.path.with_suffix(".lock")):
            data = self._read()
            if objective is not None:
                data["objective"] = objective
            if title is not None:
                data["title"] = title
            if status_reason is not None:
                data["status_reason"] = status_reason
            if summary_update:
                data.setdefault("summary", {}).update(summary_update)
            self._write(data)
            return TaskRecord.from_dict(data)


def cancel_request_path_for(state_path: Path) -> Path:
    """Return the durable cross-process cancel control file beside `task_state.json`."""
    return Path(state_path).parent / "cancel_request.json"


def _atomic_write_cancel(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_cancel_request(path: Path) -> dict[str, Any] | None:
    p = Path(path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def write_cancel_request(
    path: Path,
    *,
    task_id: str,
    reason: str = "user_requested",
    requested_by: str = "user",
) -> dict[str, Any]:
    """Atomically write or update a durable cross-process cancellation request."""
    p = Path(path)
    lock = TaskLifecycleStore._get_lock(p)
    now_ts = round(time.time(), 3)
    with lock:
        existing = read_cancel_request(p)
        if existing and existing.get("task_id") == task_id and existing.get("acknowledged_at") is None:
            existing["reason"] = reason or existing.get("reason") or "user_requested"
            existing["updated_at"] = now_ts
            _atomic_write_cancel(p, existing)
            return existing
        payload: dict[str, Any] = {
            "task_id": task_id,
            "requested_at": now_ts,
            "updated_at": now_ts,
            "requested_by": requested_by,
            "reason": reason or "user_requested",
            "acknowledged_at": None,
            "acknowledged_by": None,
        }
        _atomic_write_cancel(p, payload)
        return payload


def ack_cancel_request(
    path: Path,
    *,
    task_id: str,
    acknowledged_by: str = "executor",
    reason: str = "",
) -> dict[str, Any]:
    """Mark a cancellation request as acknowledged by the running executor (or offline service)."""
    p = Path(path)
    lock = TaskLifecycleStore._get_lock(p)
    now_ts = round(time.time(), 3)
    with lock:
        existing = read_cancel_request(p) or {
            "task_id": task_id,
            "requested_at": now_ts,
            "updated_at": now_ts,
            "requested_by": "user",
            "reason": reason or "user_requested",
        }
        if existing.get("acknowledged_at") is None:
            existing["acknowledged_at"] = now_ts
        existing["acknowledged_by"] = acknowledged_by
        existing["updated_at"] = now_ts
        if reason and not existing.get("reason"):
            existing["reason"] = reason
        _atomic_write_cancel(p, existing)
        return existing


def clear_cancel_request(path: Path) -> None:
    """Remove any stale cancel request file when a task is explicitly resumed."""
    p = Path(path)
    lock = TaskLifecycleStore._get_lock(p)
    with lock:
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass
