"""Native Self-Organizing `team` Structured Tool (L1 Core Mechanism).

Gives the model OS-level process/team primitives so IT can decide whether to work solo
or dynamically organize any multi-agent topology (parallel readers, competing hypotheses,
skeptical verifier, planner/worker, etc.) under hard budget, depth, concurrency, and
crash-cleanup boundaries.

Key invariants:
  - Single static tool schema (`team` with `action` param) -> Prompt Cache friendly.
  - ToolMeta declares `can_spawn=True, allowed_in_settlement=False` -> Settlement blocks
    spawning automatically via metadata (zero hardcoded regexes).
  - `spawn` is asynchronous & non-blocking; `wait` always requires a bounded timeout.
  - Shared unified `BudgetLedger` reservation/settlement + concurrency & depth limits.
  - Process/thread crash recovery & `shutdown_all()` guaranteed cleanup.
  - Peer trace search (`search_traces` / `read_trace`) allows reusing intermediate work
    without bloating the parent context window.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from rill.core.budget import BudgetLedger
from rill.core.tool_meta import ToolMeta


def team_tool_spec() -> dict[str, Any]:
    """Static JSON schema for the native `team` tool (never mutated between turns)."""
    return {
        "type": "function",
        "name": "team",
        "description": (
            "Self-organize optional teammates under shared budget and safety boundaries. "
            "Use action='fanout' to launch a parallel batch of teammates in ONE call (optionally with wait_all=true to collect results together), "
            "action='spawn' (async, non-blocking) to delegate a single specialist, 'status' to inspect, "
            "'wait' (with timeout_s) to wait for results, 'message'/'steer' to guide a running teammate, "
            "'stop' to cancel one, and 'search_traces'/'read_trace' to inspect peer outputs on demand. "
            "Teammates automatically receive the shared blackboard digest and write their results back on completion."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["spawn", "fanout", "status", "wait", "message", "steer", "stop", "search_traces", "read_trace"],
                    "description": "Team management operation.",
                },
                "name": {
                    "type": "string",
                    "description": "Short unique teammate name (e.g., 'parser-reader', 'verifier-1').",
                },
                "names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of teammate names for action='wait'.",
                },
                "specs": {
                    "type": "array",
                    "description": "Batch of teammate specs for action='fanout' (each: {name, role, task, max_turns?, timeout_s?, budget_cap_usd?, effort?}).",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "role": {"type": "string"},
                            "task": {"type": "string"},
                            "max_turns": {"type": "integer"},
                            "timeout_s": {"type": "integer"},
                            "budget_cap_usd": {"type": "number"},
                            "effort": {"type": "string", "enum": ["low", "medium", "high"]},
                        },
                        "required": ["name", "task"],
                        "additionalProperties": False,
                    },
                },
                "wait_all": {
                    "type": "boolean",
                    "description": "For action='fanout': if true, wait up to timeout_s for all spawned teammates to finish before returning.",
                },
                "role": {
                    "type": "string",
                    "description": "Role description for action='spawn'.",
                },
                "task": {
                    "type": "string",
                    "description": "Self-contained assignment for action='spawn'.",
                },
                "text": {
                    "type": "string",
                    "description": "Message or course-correction text for action='message' or 'steer'.",
                },
                "query": {
                    "type": "string",
                    "description": "Search keyword or regex for action='search_traces'.",
                },
                "timeout_s": {
                    "type": "integer",
                    "description": "Wait timeout in seconds (1-300) for action='wait'/'fanout', or per-teammate wall limit for 'spawn'.",
                },
                "max_turns": {
                    "type": "integer",
                    "description": "Optional max turns for a spawned teammate (default 14).",
                },
                "budget_cap_usd": {
                    "type": "number",
                    "description": "Optional per-teammate soft/hard USD cap reserved from the shared budget.",
                },
                "effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "Optional reasoning effort override for action='spawn'/'fanout' (default 'low' for fast parallel scanning; use 'medium'/'high' for deep verification).",
                },
                "start_line": {
                    "type": "integer",
                    "description": "1-based start line for action='read_trace'.",
                },
                "max_lines": {
                    "type": "integer",
                    "description": "Max lines (1-200) for action='read_trace'.",
                },
                "max_hits": {
                    "type": "integer",
                    "description": "Max matches (1-30) for action='search_traces'.",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    }


def team_tool_meta() -> ToolMeta:
    return ToolMeta(
        name="team",
        read_only=False,
        can_spawn=True,
        writes_state=True,
        timeout_class="long",
        consumes_budget=True,
        allowed_in_settlement=False,
    )


@dataclass
class TeammateHandle:
    name: str
    role: str
    task: str
    session_dir: Path
    status: str = "queued"  # "queued" | "running" | "done" | "stopped" | "error"
    started_at: float = 0.0
    ended_at: float = 0.0
    reservation_id: str | None = None
    reserved_usd: float = 0.0
    cost_usd: float | None = 0.0
    cost_known: bool = True
    turns: int = 0
    reply: str = ""
    error: str = ""
    mailbox: list[dict[str, Any]] = field(default_factory=list)
    _cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _done_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _live_steer_cb: Callable[[str], None] | None = field(default=None, repr=False)
    _live_cancel_cb: Callable[[], None] | None = field(default=None, repr=False)
    _thread: threading.Thread | None = field(default=None, repr=False)


# Signature of worker runner injected by the runtime/caller:
#   runner(handle, spec_dict) -> dict(status, reply, cost_usd, cost_known, turns, error?)
WorkerRunnerFn = Callable[[TeammateHandle, dict[str, Any]], dict[str, Any]]


def _sanitize_name(raw: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", (raw or "").strip()).strip("_")[:32]
    return clean or f"member_{uuid.uuid4().hex[:6]}"


class TeamManager:
    """Thread-safe lifecycle manager for self-organized teammates under shared guardrails."""

    def __init__(
        self,
        *,
        team_dir: Path,
        workdir: Path,
        budget_ledger: BudgetLedger,
        worker_runner: WorkerRunnerFn,
        current_depth: int = 0,
        max_depth: int = 1,
        max_members: int = 16,
        max_concurrency: int = 3,
        default_member_reserve_usd: float = 0.02,
        blackboard_digest_fn: Callable[[], str] | None = None,
        on_member_done: Callable[[TeammateHandle], None] | None = None,
    ) -> None:
        self.team_dir = Path(team_dir)
        self.team_dir.mkdir(parents=True, exist_ok=True)
        self.workdir = Path(workdir)
        self.budget_ledger = budget_ledger
        self.worker_runner = worker_runner
        self.current_depth = int(current_depth)
        self.max_depth = int(max_depth)
        self.max_members = max(1, int(max_members))
        self.max_concurrency = max(1, int(max_concurrency))
        self.default_member_reserve_usd = max(0.0, float(default_member_reserve_usd))
        self.blackboard_digest_fn = blackboard_digest_fn
        self.on_member_done = on_member_done

        self._lock = threading.Lock()
        self._sem = threading.Semaphore(self.max_concurrency)
        self._members: dict[str, TeammateHandle] = {}
        self._shutdown = False
        self._state_path = self.team_dir / "team_state.json"

    def _persist_state_locked(self) -> None:
        snap = {
            "updated_at": round(time.time(), 3),
            "depth": self.current_depth,
            "max_depth": self.max_depth,
            "max_members": self.max_members,
            "max_concurrency": self.max_concurrency,
            "members": {
                k: {
                    "name": h.name,
                    "role": h.role,
                    "status": h.status,
                    "started_at": h.started_at,
                    "ended_at": h.ended_at,
                    "turns": h.turns,
                    "cost_usd": h.cost_usd,
                    "cost_known": h.cost_known,
                    "error": h.error,
                    "reply_len": len(h.reply),
                    "messages_count": len(h.mailbox),
                    "session_dir": str(h.session_dir),
                }
                for k, h in self._members.items()
            },
        }
        tmp = self._state_path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(snap, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self._state_path)

    def spawn(
        self,
        *,
        name: str,
        role: str,
        task: str,
        max_turns: int = 14,
        timeout_s: int = 300,
        budget_cap_usd: float | None = None,
        effort: str = "low",
    ) -> dict[str, Any]:
        if self._shutdown:
            return {"ok": False, "error": "team manager is shutting down"}
        if self.current_depth >= self.max_depth:
            return {
                "ok": False,
                "error": f"max team recursion depth reached ({self.current_depth}/{self.max_depth})",
            }
        clean_name = _sanitize_name(name)
        est_reserve = float(budget_cap_usd) if budget_cap_usd is not None else self.default_member_reserve_usd

        with self._lock:
            if clean_name in self._members:
                return {"ok": False, "error": f"teammate {clean_name!r} already exists; pick a distinct name"}
            if len(self._members) >= self.max_members:
                return {"ok": False, "error": f"max teammates reached ({len(self._members)}/{self.max_members})"}

            res = self.budget_ledger.reserve(
                "team",
                estimated_usd=est_reserve,
                actor=clean_name,
                note=f"spawn:{role[:40]}",
            )
            if not res.ok:
                return {"ok": False, "error": res.reason}

            sess_dir = self.team_dir / "members" / clean_name
            sess_dir.mkdir(parents=True, exist_ok=True)
            handle = TeammateHandle(
                name=clean_name,
                role=role or "specialist",
                task=task,
                session_dir=sess_dir,
                status="queued",
                reservation_id=res.reservation_id,
                reserved_usd=res.reserved_usd,
            )
            self._members[clean_name] = handle
            self._persist_state_locked()

        bb_digest = ""
        if self.blackboard_digest_fn is not None:
            try:
                bb_digest = str(self.blackboard_digest_fn() or "").strip()
            except Exception:
                bb_digest = ""

        spec_dict = {
            "name": clean_name,
            "role": handle.role,
            "task": task,
            "blackboard_digest": bb_digest,
            "workdir": self.workdir,
            "session_dir": sess_dir,
            "max_turns": max(2, min(int(max_turns), 40)),
            "max_wall_s": max(15, min(int(timeout_s), 1800)),
            "budget_cap_usd": budget_cap_usd,
            "effort": effort if effort in ("low", "medium", "high") else "low",
            "depth": self.current_depth + 1,
        }

        def _worker_thread() -> None:
            acquired = False
            try:
                self._sem.acquire()
                acquired = True
                if handle._cancel_event.is_set() or self._shutdown:
                    with self._lock:
                        handle.status = "stopped"
                        handle.ended_at = round(time.time(), 3)
                        if handle.reservation_id:
                            self.budget_ledger.release(handle.reservation_id)
                            handle.reservation_id = None
                        self._persist_state_locked()
                    return

                with self._lock:
                    handle.status = "running"
                    handle.started_at = round(time.time(), 3)
                    self._persist_state_locked()

                out = self.worker_runner(handle, spec_dict)
                with self._lock:
                    was_stopped = handle._cancel_event.is_set()
                    handle.status = "stopped" if was_stopped else str(out.get("status") or "done")
                    handle.reply = str(out.get("reply") or "")
                    handle.error = str(out.get("error") or "")
                    handle.turns = int(out.get("turns") or 0)
                    cost_known = bool(out.get("cost_known", True))
                    raw_cost = out.get("cost_usd")
                    handle.cost_known = cost_known
                    handle.cost_usd = (round(float(raw_cost), 6) if (cost_known and raw_cost is not None) else None)
                    handle.ended_at = round(time.time(), 3)
                    # Settle into unified BudgetLedger if runner hasn't already settled directly
                    if handle.reservation_id is not None:
                        if out.get("settled_in_ledger"):
                            self.budget_ledger.release(handle.reservation_id)
                        else:
                            self.budget_ledger.settle(
                                "team",
                                actual_usd=handle.cost_usd,
                                cost_known=cost_known,
                                reservation_id=handle.reservation_id,
                                actor=handle.name,
                                model=str(out.get("model") or ""),
                                input_tokens=int(out.get("input_tokens") or 0),
                                cached_tokens=int(out.get("cached_tokens") or 0),
                                output_tokens=int(out.get("output_tokens") or 0),
                                note=f"role:{handle.role[:40]}",
                            )
                        handle.reservation_id = None
                    self._persist_state_locked()
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    handle.status = "error"
                    handle.error = f"{exc.__class__.__name__}: {exc}"
                    handle.ended_at = round(time.time(), 3)
                    if handle.reservation_id is not None:
                        self.budget_ledger.release(handle.reservation_id)
                        handle.reservation_id = None
                    self._persist_state_locked()
            finally:
                if self.on_member_done is not None:
                    try:
                        self.on_member_done(handle)
                    except Exception:
                        pass
                handle._done_event.set()
                if acquired:
                    self._sem.release()

        t = threading.Thread(target=_worker_thread, name=f"rill-team-{clean_name}", daemon=True)
        handle._thread = t
        t.start()
        return {
            "ok": True,
            "name": clean_name,
            "role": handle.role,
            "status": "queued",
            "reserved_usd": handle.reserved_usd,
        }

    def fanout(
        self,
        specs: list[dict[str, Any]],
        *,
        wait_all: bool = False,
        timeout_s: int = 180,
    ) -> dict[str, Any]:
        """Launch a batch of parallel teammates in one call under shared budget/concurrency caps."""
        if not isinstance(specs, list) or not specs:
            return {"ok": False, "error": "action='fanout' requires a non-empty specs list"}
        results: list[dict[str, Any]] = []
        spawned_names: list[str] = []
        for idx, item in enumerate(specs, 1):
            if not isinstance(item, dict):
                results.append({"ok": False, "index": idx, "error": "spec item must be an object"})
                continue
            name = str(item.get("name") or f"worker_{idx}").strip()
            role = str(item.get("role") or "specialist").strip()
            task = str(item.get("task") or "").strip()
            if not task:
                results.append({"ok": False, "name": name, "error": "missing non-empty task"})
                continue
            r = self.spawn(
                name=name,
                role=role,
                task=task,
                max_turns=int(item.get("max_turns") or 14),
                timeout_s=int(item.get("timeout_s") or 300),
                budget_cap_usd=(float(item["budget_cap_usd"]) if item.get("budget_cap_usd") is not None else None),
                effort=str(item.get("effort") or "low"),
            )
            results.append(r)
            if r.get("ok") and r.get("name"):
                spawned_names.append(str(r["name"]))

        out: dict[str, Any] = {
            "ok": bool(spawned_names),
            "spawned": spawned_names,
            "results": results,
        }
        if wait_all and spawned_names:
            waited = self.wait(spawned_names, timeout_s=timeout_s)
            out["waited"] = True
            out["timed_out"] = waited.get("timed_out", False)
            out["members"] = waited.get("members", [])
            out["budget"] = waited.get("budget")
        return out

    def status(self, name: str | None = None) -> dict[str, Any]:
        with self._lock:
            if name:
                h = self._members.get(name)
                if not h:
                    return {"ok": False, "error": f"unknown teammate {name!r}"}
                items = [h]
            else:
                items = list(self._members.values())
            now_ts = time.time()
            members_out = []
            for h in items:
                elapsed = round((h.ended_at or now_ts) - h.started_at, 1) if h.started_at else 0.0
                members_out.append({
                    "name": h.name,
                    "role": h.role,
                    "status": h.status,
                    "turns": h.turns,
                    "elapsed_s": elapsed,
                    "cost_usd": h.cost_usd,
                    "cost_known": h.cost_known,
                    "error": h.error or None,
                    "messages_sent": len(h.mailbox),
                    "reply_preview": h.reply[:400] if h.reply else "",
                })
            return {
                "ok": True,
                "members": members_out,
                "budget": self.budget_ledger.summary(),
            }

    def wait(self, names: list[str] | None = None, *, timeout_s: int = 60) -> dict[str, Any]:
        cap = max(1, min(int(timeout_s), 300))
        with self._lock:
            if names:
                missing = [n for n in names if n not in self._members]
                if missing:
                    return {"ok": False, "error": f"unknown teammate(s): {missing}"}
                targets = [self._members[n] for n in names]
            else:
                targets = [h for h in self._members.values() if h.status in ("queued", "running")]
                if not targets:
                    targets = list(self._members.values())
        if not targets:
            return {"ok": True, "timed_out": False, "members": []}

        deadline = time.time() + cap
        for h in targets:
            rem = max(0.0, deadline - time.time())
            h._done_event.wait(timeout=rem)

        timed_out = any(not h._done_event.is_set() for h in targets)
        st = self.status()
        wanted = {h.name for h in targets}
        return {
            "ok": True,
            "timed_out": timed_out,
            "members": [m for m in st["members"] if m["name"] in wanted],
            "budget": st["budget"],
        }

    def send_message(self, name: str, text: str, *, steer: bool = False) -> dict[str, Any]:
        with self._lock:
            h = self._members.get(name)
            if not h:
                return {"ok": False, "error": f"unknown teammate {name!r}"}
            entry = {
                "ts": round(time.time(), 3),
                "kind": "steer" if steer else "message",
                "text": text,
            }
            h.mailbox.append(entry)
            mb_file = h.session_dir / "mailbox.jsonl"
            with mb_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            cb = h._live_steer_cb
            self._persist_state_locked()
        delivered_live = False
        if cb is not None:
            try:
                cb(f"[team {'steer' if steer else 'message'}] {text}")
                delivered_live = True
            except Exception:
                delivered_live = False
        return {"ok": True, "name": name, "delivered_live": delivered_live, "status": h.status}

    def stop(self, name: str) -> dict[str, Any]:
        with self._lock:
            h = self._members.get(name)
            if not h:
                return {"ok": False, "error": f"unknown teammate {name!r}"}
            h._cancel_event.set()
            cb = h._live_cancel_cb
        if cb is not None:
            try:
                cb()
            except Exception:
                pass
        h._done_event.wait(timeout=5.0)
        with self._lock:
            if h.status in ("queued", "running"):
                h.status = "stopped"
                h.ended_at = round(time.time(), 3)
            if h.reservation_id is not None:
                self.budget_ledger.release(h.reservation_id)
                h.reservation_id = None
            self._persist_state_locked()
            st = h.status
        return {"ok": True, "name": name, "status": st}

    def search_traces(self, query: str, *, member: str | None = None, max_hits: int = 10) -> dict[str, Any]:
        if not query.strip():
            return {"ok": False, "error": "query must be non-empty"}
        limit = max(1, min(int(max_hits), 30))
        try:
            pat = re.compile(query, re.I)
        except re.error:
            pat = re.compile(re.escape(query), re.I)

        with self._lock:
            handles = [self._members[member]] if (member and member in self._members) else list(self._members.values())
        if member and not handles:
            return {"ok": False, "error": f"unknown teammate {member!r}"}

        hits: list[dict[str, Any]] = []
        for h in handles:
            cand_files: list[Path] = []
            j = h.session_dir / "log" / "journal.jsonl"
            if j.is_file():
                cand_files.append(j)
            od = h.session_dir / "log" / "outputs"
            if od.is_dir():
                cand_files.extend(sorted(od.glob("*.txt")))
            rmd = h.session_dir / "log" / "result.md"
            if rmd.is_file():
                cand_files.append(rmd)
            for cf in cand_files:
                try:
                    lines = cf.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                for idx, line in enumerate(lines, 1):
                    if pat.search(line):
                        hits.append({
                            "member": h.name,
                            "file": str(cf.relative_to(h.session_dir)).replace("\\", "/"),
                            "line": idx,
                            "snippet": line[:240],
                        })
                        if len(hits) >= limit:
                            return {"ok": True, "query": query, "hits": hits, "truncated": True}
        return {"ok": True, "query": query, "hits": hits, "truncated": False}

    def read_trace(self, member: str, *, start_line: int = 1, max_lines: int = 80) -> dict[str, Any]:
        with self._lock:
            h = self._members.get(member)
        if not h:
            return {"ok": False, "error": f"unknown teammate {member!r}"}
        j = h.session_dir / "log" / "journal.jsonl"
        r = h.session_dir / "log" / "result.md"
        target = j if j.is_file() else (r if r.is_file() else None)
        if target is None:
            return {
                "ok": True,
                "member": member,
                "source": "memory",
                "content": h.reply[:4000],
            }
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        s = max(1, int(start_line))
        n = max(1, min(int(max_lines), 200))
        chunk = lines[s - 1 : s - 1 + n]
        return {
            "ok": True,
            "member": member,
            "source": str(target.relative_to(h.session_dir)).replace("\\", "/"),
            "total_lines": len(lines),
            "start_line": s,
            "content": "\n".join(f"{s + i}: {ln[:300]}" for i, ln in enumerate(chunk)),
        }

    def shutdown_all(self) -> None:
        """Guaranteed cleanup on parent exit/crash: cancel all teammates & release reservations."""
        self._shutdown = True
        with self._lock:
            handles = list(self._members.values())
        for h in handles:
            h._cancel_event.set()
            if h._live_cancel_cb is not None:
                try:
                    h._live_cancel_cb()
                except Exception:
                    pass
        for h in handles:
            if h._thread is not None and h._thread.is_alive():
                h._thread.join(timeout=3.0)
        with self._lock:
            for h in handles:
                if h.status in ("queued", "running"):
                    h.status = "stopped"
                    h.ended_at = round(time.time(), 3)
                if h.reservation_id is not None:
                    self.budget_ledger.release(h.reservation_id)
                    h.reservation_id = None
            self._persist_state_locked()


def build_team_tool_handler(manager: TeamManager) -> Callable[[dict[str, Any], int], str]:
    """Build the native `team` structured tool handler bound to a TeamManager."""

    def _handle(args: dict[str, Any], _k: int) -> str:
        action = str(args.get("action") or "").strip().lower()
        if action == "spawn":
            name = str(args.get("name") or "").strip()
            role = str(args.get("role") or "specialist").strip()
            task = str(args.get("task") or "").strip()
            if not name or not task:
                return json.dumps({"ok": False, "error": "action='spawn' requires non-empty name and task"})
            res = manager.spawn(
                name=name,
                role=role,
                task=task,
                max_turns=int(args.get("max_turns") or 14),
                timeout_s=int(args.get("timeout_s") or 300),
                budget_cap_usd=(float(args["budget_cap_usd"]) if args.get("budget_cap_usd") is not None else None),
                effort=str(args.get("effort") or "low"),
            )
            return json.dumps(res, indent=2, ensure_ascii=False)
        if action == "fanout":
            specs = args.get("specs")
            if not isinstance(specs, list) or not specs:
                return json.dumps({"ok": False, "error": "action='fanout' requires non-empty specs list"})
            res = manager.fanout(
                specs,
                wait_all=bool(args.get("wait_all", False)),
                timeout_s=int(args.get("timeout_s") or 180),
            )
            return json.dumps(res, indent=2, ensure_ascii=False)
        if action == "status":
            return json.dumps(manager.status(args.get("name")), indent=2, ensure_ascii=False)
        if action == "wait":
            names = args.get("names")
            if isinstance(names, str):
                names = [names]
            elif args.get("name") and not names:
                names = [str(args["name"])]
            return json.dumps(
                manager.wait(names, timeout_s=int(args.get("timeout_s") or 60)),
                indent=2,
                ensure_ascii=False,
            )
        if action in ("message", "steer"):
            name = str(args.get("name") or "").strip()
            text = str(args.get("text") or "").strip()
            if not name or not text:
                return json.dumps({"ok": False, "error": f"action={action!r} requires name and text"})
            return json.dumps(manager.send_message(name, text, steer=(action == "steer")), indent=2, ensure_ascii=False)
        if action == "stop":
            name = str(args.get("name") or "").strip()
            if not name:
                return json.dumps({"ok": False, "error": "action='stop' requires name"})
            return json.dumps(manager.stop(name), indent=2, ensure_ascii=False)
        if action == "search_traces":
            q = str(args.get("query") or "").strip()
            return json.dumps(
                manager.search_traces(q, member=args.get("name"), max_hits=int(args.get("max_hits") or 10)),
                indent=2,
                ensure_ascii=False,
            )
        if action == "read_trace":
            name = str(args.get("name") or "").strip()
            if not name:
                return json.dumps({"ok": False, "error": "action='read_trace' requires name"})
            return json.dumps(
                manager.read_trace(
                    name,
                    start_line=int(args.get("start_line") or 1),
                    max_lines=int(args.get("max_lines") or 80),
                ),
                indent=2,
                ensure_ascii=False,
            )
        return json.dumps({"ok": False, "error": f"unsupported team action: {action!r}"})

    return _handle
