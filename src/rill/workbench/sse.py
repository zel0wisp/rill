"""Zero-gap Server-Sent Events (SSE) bridge over `EventBus` and `events.jsonl`.

Guarantees:
  - Subscribe-before-replay ordering so no live event is ever lost between historical
    replay and live streaming.
  - Strict `seq` deduplication honoring both HTTP `Last-Event-ID` and `?after_seq=`.
  - Periodic `bus.sync_external()` polling so events emitted by external CLI processes
    (e.g. `rill tasks stop` / `rill tasks goal --approve`) stream live to browsers.
  - Guaranteed `unsubscribe()` cleanup on disconnect, cancellation, or stream close.
"""
from __future__ import annotations

import asyncio
import time
from typing import AsyncIterator

from rill.core.events import RillEvent
from rill.core.lifecycle import TERMINAL_STATUSES
from rill.service.manager import RillService


def parse_last_event_id(header_value: str | None, query_after_seq: int = 0) -> int:
    """Resolve effective `after_seq` cursor from `Last-Event-ID` header and query param."""
    cursor = max(0, int(query_after_seq or 0))
    if header_value:
        try:
            cursor = max(cursor, int(header_value.strip()))
        except ValueError:
            pass
    return cursor


async def stream_task_events(
    service: RillService,
    task_id: str,
    *,
    after_seq: int = 0,
    event_types: set[str] | None = None,
    follow: bool = True,
    close_on_terminal: bool = False,
    heartbeat_s: float = 15.0,
    poll_s: float = 0.15,
) -> AsyncIterator[str]:
    """Yield SSE frames (`id`, `event`, `data`) for `task_id` with zero-gap replay."""
    bus = service._get_event_bus(task_id)
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[RillEvent] = asyncio.Queue()

    def _on_event(ev: RillEvent) -> None:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, ev)
        except RuntimeError:
            # Event loop closed during shutdown
            pass

    # 1. Subscribe BEFORE reading disk history to eliminate the replay/live race window
    sub_id = bus.subscribe(_on_event)
    cursor = max(0, int(after_seq))
    last_emit_ts = time.monotonic()

    try:
        # 2. Sync any external appends and replay persisted events > cursor
        await asyncio.to_thread(bus.sync_external)
        historical = await asyncio.to_thread(bus.read_since, after_seq=cursor)
        for ev in historical:
            if ev.seq <= cursor:
                continue
            cursor = ev.seq
            if event_types is None or ev.type in event_types:
                yield ev.to_sse()
                last_emit_ts = time.monotonic()

        if not follow:
            return

        # An external CLI persists the lifecycle state before appending the final
        # events. Its handle is invisible to this service's in-process registry.
        pending: tuple[str, int] | None = None
        pending_since = 0.0

        async def _is_terminal_ready() -> bool:
            nonlocal pending, pending_since
            if not close_on_terminal or service.is_active(task_id):
                return False
            rec = await asyncio.to_thread(service.store.get_record, task_id)
            if rec is None or rec.status not in TERMINAL_STATUSES | {"idle", "paused", "waiting_approval"}:
                pending = None
                return False
            marker = (rec.status, await asyncio.to_thread(lambda: bus.last_seq))
            if marker == pending:
                # Don't hang forever on legacy or interrupted logs with no final event.
                return time.monotonic() - pending_since >= 5.0
            pending, pending_since = marker, time.monotonic()
            final_type = f"task.{rec.status}"
            # Look behind the reconnect cursor, independent of the client's type
            # filter. Discard terminal markers from previous attempts on resume.
            events = await asyncio.to_thread(
                bus.read_since, event_types={"task.status_changed", final_type}
            )
            changed = finished = False
            for event in events:
                if event.type == "task.status_changed":
                    changed = event.payload.get("to") == rec.status
                    if not changed:
                        finished = False
                elif event.type == final_type:
                    finished = True
            # Blocked tasks only emit a status change. Exceptions may publish
            # task.failed before the status change, so both orders are valid.
            return changed and (rec.status in {"blocked", "idle", "paused", "waiting_approval"} or finished)

        # 3. Live stream loop with cross-process sync and keepalive heartbeats
        wait_step = max(0.02, min(float(poll_s), float(heartbeat_s)))
        while not await _is_terminal_ready():
            try:
                ev = await asyncio.wait_for(queue.get(), timeout=wait_step)
                if ev.seq > cursor:
                    cursor = ev.seq
                    if event_types is None or ev.type in event_types:
                        yield ev.to_sse()
                        last_emit_ts = time.monotonic()
            except asyncio.TimeoutError:
                # Pull events emitted by other OS processes (e.g. CLI `rill tasks stop`)
                await asyncio.to_thread(bus.sync_external)
                while not queue.empty():
                    ev = queue.get_nowait()
                    if ev.seq <= cursor:
                        continue
                    cursor = ev.seq
                    if event_types is None or ev.type in event_types:
                        yield ev.to_sse()
                        last_emit_ts = time.monotonic()

            if time.monotonic() - last_emit_ts >= heartbeat_s:
                yield ": ping\n\n"
                last_emit_ts = time.monotonic()

        # Final disk replay also covers callbacks still scheduled on the loop.
        for ev in await asyncio.to_thread(bus.read_since, after_seq=cursor):
            if ev.seq > cursor:
                cursor = ev.seq
                if event_types is None or ev.type in event_types:
                    yield ev.to_sse()
    finally:
        bus.unsubscribe(sub_id)
