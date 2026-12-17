"""Unified structured event system (`events.jsonl` + shared cross-process EventBus, L1 Core).

Provides a single append-only, strictly monotonic event stream consumed by CLI,
offline reporters, and Workbench Server-Sent Events (SSE) with reconnect replay via `seq`.

Multiple `EventBus` instances targeting the same `events.jsonl` path (whether in-process
across services/handlers or across separate OS processes) share:
  - Per-path in-process synchronization and live subscriber fan-out (`_PathChannel`)
  - OS-level file locking (`fcntl.flock` on POSIX / `msvcrt.locking` on Windows)
  - Disk-synchronized monotonic `seq` allocation so duplicate `seq` values and missed
    reconnect replays cannot occur.
"""
from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

EVENT_SCHEMA_VERSION = 1

KNOWN_EVENT_TYPES: frozenset[str] = frozenset({
    # Lifecycle
    "task.created",
    "task.status_changed",
    "task.stop_requested",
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
    # Interactive conversation
    "chat.user_message",
    "chat.assistant_delta",
    "chat.assistant_message",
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


@contextlib.contextmanager
def _cross_process_file_lock(lock_path: Path, *, timeout_s: float = 10.0) -> Iterator[None]:
    """Acquire an OS-level exclusive lock on `lock_path` (must be called under in-process lock)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is not None:
        with lock_path.open("a+b") as lfh:
            try:
                flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if timeout_s == 0 else 0)
                fcntl.flock(lfh.fileno(), flags)
            except BlockingIOError as exc:
                raise TimeoutError(f"Lock already held: {lock_path}") from exc
            try:
                yield
            finally:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
        return

    if msvcrt is not None:
        with lock_path.open("a+b") as lfh:
            lfh.seek(0, os.SEEK_END)
            if lfh.tell() == 0:
                lfh.write(b"0")
                lfh.flush()
            deadline = time.monotonic() + timeout_s
            locked = False
            while True:
                lfh.seek(0)
                try:
                    msvcrt.locking(lfh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for event lock {lock_path}")
                    time.sleep(0.005)
            try:
                yield
            finally:
                if locked:
                    lfh.seek(0)
                    try:
                        msvcrt.locking(lfh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
        return

    yield


class _PathChannel:
    """Shared per-path synchronization, monotonic sequence state, and subscriber broker."""

    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self.lock = threading.Lock()
        self.subscribers: dict[int, EventSubscriber] = {}
        self.pending: deque[tuple[list[EventSubscriber], list[RillEvent]]] = deque()
        self.dispatching = False
        self.next_sub_id = 1
        self.last_seq = 0
        self.last_file_size = 0
        self._init_from_disk()

    def _init_from_disk(self) -> None:
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with _cross_process_file_lock(self.lock_path):
                self._sync_from_disk_locked(collect_external=False)

    def queue_locked(self, events: list[RillEvent]) -> None:
        if events and self.subscribers:
            self.pending.append((list(self.subscribers.values()), events))

    def drain(self) -> None:
        """One dispatcher per path. Nested emits queue behind the current batch."""
        with self.lock:
            if self.dispatching or not self.pending:
                return
            self.dispatching = True
        while True:
            with self.lock:
                if not self.pending:
                    self.dispatching = False
                    return
                subscribers, events = self.pending.popleft()
            # Callbacks may emit more events. Never hold either lock here.
            for event in events:
                for callback in subscribers:
                    try:
                        callback(event)
                    except Exception:
                        # A faulty subscriber must not prevent delivery to others.
                        continue

    def _sync_from_disk_locked(
        self, *, collect_external: bool = True, for_append: bool = False
    ) -> list[RillEvent]:
        """Synchronize in-memory `last_seq` & byte offset with on-disk `events.jsonl`.

        Must be called while holding `self.lock` and `_cross_process_file_lock(self.lock_path)`.
        """
        if not self.path.is_file():
            self.last_seq = 0
            self.last_file_size = 0
            return []
        try:
            cur_size = self.path.stat().st_size
        except OSError:
            if for_append:
                raise
            return []
        if cur_size == self.last_file_size:
            return []

        prev_seq = self.last_seq
        if cur_size < self.last_file_size:
            # File was truncated or recreated; rescan from the beginning
            offset = 0
            self.last_seq = 0
            prev_seq = 0
        else:
            offset = self.last_file_size

        new_events: list[RillEvent] = []
        try:
            with self.path.open("rb") as fh:
                fh.seek(offset)
                raw_chunk = fh.read()
                end_pos = fh.tell()
        except OSError:
            if for_append:
                raise
            return []

        # Under the exclusive writer lock, isolate a torn tail from the next record.
        # A complete JSON object missing just its newline still owns its sequence.
        if for_append and raw_chunk and not raw_chunk.endswith(b"\n"):
            with self.path.open("ab") as fh:
                fh.write(b"\n")
            raw_chunk += b"\n"

        # Only advance past complete newline-terminated records to avoid splitting a concurrent write
        if raw_chunk:
            last_nl = raw_chunk.rfind(b"\n")
            if last_nl == -1:
                return []
            complete_chunk = raw_chunk[: last_nl + 1]
            new_offset = offset + len(complete_chunk)
            for raw_line in complete_chunk.splitlines():
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    ev = RillEvent.from_dict(json.loads(text))
                except (ValueError, KeyError, TypeError):
                    continue
                if ev.seq > self.last_seq:
                    self.last_seq = ev.seq
                if collect_external and ev.seq > prev_seq:
                    new_events.append(ev)
            self.last_file_size = new_offset
        else:
            self.last_file_size = end_pos
        return new_events


class EventBus:
    """Thread-safe, cross-process-safe JSONL event emitter & shared pub/sub bus for a task."""

    _channels_guard = threading.Lock()
    _channels: dict[str, _PathChannel] = {}

    def __init__(self, path: Path, *, task_id: str) -> None:
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.task_id = task_id
        self._channel = self._get_channel(self.path)

    @classmethod
    def for_path(cls, path: Path, *, task_id: str) -> "EventBus":
        """Return an `EventBus` bound to the shared per-path channel for `path`."""
        return cls(path, task_id=task_id)

    @classmethod
    def _get_channel(cls, path: Path) -> _PathChannel:
        key = str(path.resolve())
        with cls._channels_guard:
            ch = cls._channels.get(key)
            if ch is None:
                ch = _PathChannel(path)
                cls._channels[key] = ch
            return ch

    @property
    def last_seq(self) -> int:
        self.sync_external()
        with self._channel.lock:
            return self._channel.last_seq

    def subscribe(self, callback: EventSubscriber) -> int:
        with self._channel.lock:
            sid = self._channel.next_sub_id
            self._channel.next_sub_id += 1
            self._channel.subscribers[sid] = callback
            return sid

    def unsubscribe(self, sub_id: int) -> None:
        with self._channel.lock:
            self._channel.subscribers.pop(sub_id, None)

    def sync_external(self) -> list[RillEvent]:
        """Pull events appended by other processes and deliver them to live subscribers."""
        with self._channel.lock:
            if self.path.is_file():
                try:
                    cur_size = self.path.stat().st_size
                except OSError:
                    return []
                if cur_size == self._channel.last_file_size:
                    return []
            with _cross_process_file_lock(self._channel.lock_path):
                external = self._channel._sync_from_disk_locked(collect_external=True)
            self._channel.queue_locked(external)
        self._channel.drain()
        return external

    def emit(
        self,
        event_type: str,
        *,
        actor: str = "system",
        payload: dict[str, Any] | None = None,
    ) -> RillEvent:
        channel = self._channel
        try:
            with channel.lock, _cross_process_file_lock(channel.lock_path):
                external = channel._sync_from_disk_locked(for_append=True)
                channel.queue_locked(external)
                ev = RillEvent(
                    seq=channel.last_seq + 1,
                    ts=round(time.time(), 3),
                    task_id=self.task_id,
                    type=event_type,
                    actor=actor,
                    payload=dict(payload or {}),
                )
                line_bytes = (ev.to_json() + "\n").encode("utf-8")
                with self.path.open("ab") as fh:
                    fh.write(line_bytes)
                    fh.flush()
                    size = fh.tell()
                channel.last_file_size = size
                channel.last_seq = ev.seq
                channel.queue_locked([ev])
        finally:
            # Deliver external records even if serializing the local event failed.
            channel.drain()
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
