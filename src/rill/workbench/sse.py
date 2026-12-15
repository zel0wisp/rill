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
        bus.sync_external()
        historical = service.store.get_events(task_id, after_seq=cursor)
        for ev in historical:
            if ev.seq <= cursor:
                continue
            cursor = ev.seq
            if event_types is None or ev.type in event_types:
                yield ev.to_sse()
                last_emit_ts = time.monotonic()

        if not follow:
            return

        def _is_terminal_ready() -> bool:
            if not close_on_terminal:
                return False
            if service.is_active(task_id):
                return False
            rec = service.store.get_record(task_id)
            return rec is not None and rec.status in TERMINAL_STATUSES

        if _is_terminal_ready():
            bus.sync_external()
            for ev in service.store.get_events(task_id, after_seq=cursor):
                if ev.seq <= cursor:
                    continue
                cursor = ev.seq
                if event_types is None or ev.type in event_types:
                    yield ev.to_sse()
            return

        # 3. Live stream loop with cross-process sync and keepalive heartbeats
        wait_step = max(0.02, min(float(poll_s), float(heartbeat_s)))
        while True:
            try:
                ev = await asyncio.wait_for(queue.get(), timeout=wait_step)
                if ev.seq > cursor:
                    cursor = ev.seq
                    if event_types is None or ev.type in event_types:
                        yield ev.to_sse()
                        last_emit_ts = time.monotonic()
            except asyncio.TimeoutError:
                # Pull events emitted by other OS processes (e.g. CLI `rill tasks stop`)
                bus.sync_external()
                while not queue.empty():
                    ev = queue.get_nowait()
                    if ev.seq <= cursor:
                        continue
                    cursor = ev.seq
                    if event_types is None or ev.type in event_types:
                        yield ev.to_sse()
                        last_emit_ts = time.monotonic()

                now_m = time.monotonic()
                if now_m - last_emit_ts >= float(heartbeat_s):
                    yield ": ping\n\n"
                    last_emit_ts = now_m

            if _is_terminal_ready():
                bus.sync_external()
                while not queue.empty():
                    ev = queue.get_nowait()
                    if ev.seq <= cursor:
                        continue
                    cursor = ev.seq
                    if event_types is None or ev.type in event_types:
                        yield ev.to_sse()
                for ev in service.store.get_events(task_id, after_seq=cursor):
                    if ev.seq <= cursor:
                        continue
                    cursor = ev.seq
                    if event_types is None or ev.type in event_types:
                        yield ev.to_sse()
                return
    finally:
        bus.unsubscribe(sub_id)
