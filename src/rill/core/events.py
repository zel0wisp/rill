"""Unified structured event system (`events.jsonl` + thread-safe EventBus, L1 Core).

Provides a single append-only, monotonically sequenced event stream consumed by CLI,
offline reporters, and Workbench Server-Sent Events (SSE) with reconnect replay via `seq`.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

EVENT_SCHEMA_VERSION = 1

KNOWN_EVENT_TYPES: frozenset[str] = frozenset({
    # Lifecycle
    "task.created",
    "task.status_changed",
    "task.completed",
    "task.failed",
    "task.stopped",
    # Execution
    "turn.started",
    "turn.finished",
    "tool.called",
    "tool.finished",
    "wave.started",
    "wave.finished",
    # Goal governance
    "goal.initialized",
    "goal.revised",
    "goal.criterion_proved",
    "goal.criterion_failed",
    "goal.proposal_submitted",
    "goal.proposal_decided",
    "goal.blocked",
    # Team collaboration
    "team.spawned",
    "team.member_finished",
    "team.steered",
    "team.stopped",
    # Governance & observability
    "budget.settled",
    "verifier.checked",
    "stuck.detected",
    "settlement.started",
    "settlement.finished",
    # Memory & Dual-Graph
    "memory.recorded",
    "memory.superseded",
    "evidence.recorded",
    "graph.updated",
})

EventSubscriber = Callable[["RillEvent"], None]


@dataclass(frozen=True)
class RillEvent:
    seq: int
    ts: float
    task_id: str
    type: str
    actor: str = "system"
    payload: dict[str, Any] = field(default_factory=dict)
    schema_version: int = EVENT_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)

    def to_sse(self) -> str:
        """Format as a standard Server-Sent Event frame with `id` for Last-Event-ID replay."""
        return f"id: {self.seq}\nevent: {self.type}\ndata: {self.to_json()}\n\n"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RillEvent":
        return cls(
            seq=int(data["seq"]),
            ts=float(data["ts"]),
            task_id=str(data["task_id"]),
            type=str(data["type"]),
            actor=str(data.get("actor") or "system"),
            payload=dict(data.get("payload") or {}),
            schema_version=int(data.get("schema_version") or EVENT_SCHEMA_VERSION),
        )


class EventBus:
    """Thread-safe JSONL-backed event emitter & in-process pub/sub bus for a task."""

    def __init__(self, path: Path, *, task_id: str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.task_id = task_id
        self._lock = threading.Lock()
        self._subscribers: dict[int, EventSubscriber] = {}
        self._next_sub_id = 1
        self._seq = self._recover_last_seq()

    def _recover_last_seq(self) -> int:
        if not self.path.is_file():
            return 0
        last = 0
        try:
            with self.path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict) and "seq" in obj:
                            last = max(last, int(obj["seq"]))
                    except (ValueError, TypeError):
                        continue
        except OSError:
            return 0
        return last

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    def subscribe(self, callback: EventSubscriber) -> int:
        with self._lock:
            sid = self._next_sub_id
            self._next_sub_id += 1
            self._subscribers[sid] = callback
            return sid

    def unsubscribe(self, sub_id: int) -> None:
        with self._lock:
            self._subscribers.pop(sub_id, None)

    def emit(
        self,
        event_type: str,
        *,
        actor: str = "system",
        payload: dict[str, Any] | None = None,
    ) -> RillEvent:
        with self._lock:
            self._seq += 1
            ev = RillEvent(
                seq=self._seq,
                ts=round(time.time(), 3),
                task_id=self.task_id,
                type=event_type,
                actor=actor,
                payload=dict(payload or {}),
            )
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(ev.to_json() + "\n")
            subs = list(self._subscribers.values())
        for cb in subs:
            try:
                cb(ev)
            except Exception:
                # Never allow a faulty UI/telemetry subscriber to crash task execution
                pass
        return ev

    def read_since(
        self,
        *,
        after_seq: int = 0,
        event_types: set[str] | tuple[str, ...] | list[str] | None = None,
        limit: int | None = None,
    ) -> list[RillEvent]:
        return read_events_jsonl(
            self.path,
            after_seq=after_seq,
            event_types=event_types,
            limit=limit,
        )


def read_events_jsonl(
    path: Path,
    *,
    after_seq: int = 0,
    event_types: set[str] | tuple[str, ...] | list[str] | None = None,
    limit: int | None = None,
) -> list[RillEvent]:
    """Read persisted events from `events.jsonl`, tolerating truncated lines cleanly."""
    p = Path(path)
    if not p.is_file():
        return []
    type_filter = set(event_types) if event_types else None
    out: list[RillEvent] = []
    with p.open("r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                ev = RillEvent.from_dict(obj)
            except (ValueError, KeyError, TypeError):
                continue
            if ev.seq <= after_seq:
                continue
            if type_filter is not None and ev.type not in type_filter:
                continue
            out.append(ev)
            if limit is not None and len(out) >= limit:
                break
    return out
