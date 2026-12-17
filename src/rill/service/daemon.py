"""Resident Worker daemon: persistent queue, heartbeat, claims and concurrency control.

The daemon schedules *when* autonomous campaign jobs start. It never decides *how*
an agent works: every task still runs in its own detached `rill.service.worker`
process with the exact `TaskRequest` pinned at enqueue time.

Layout under `<RILL_HOME>`::

    worker/worker.json     status + heartbeat of the live daemon
    worker/worker.lock     OS lock held by the single live daemon
    worker/stop.request    graceful stop request
    worker/worker.log      daemon log
    worker/claims/<id>.json  per-task claim / attempt bookkeeping
    worker/tasks/<id>.log    child process output
"""
from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rill.core.events import _cross_process_file_lock
from rill.core.lifecycle import TaskLifecycleStore, new_task_id
from rill.service.store import _atomic_write_json
from rill.service.worker_config import load_worker_config, worker_config_path

AUTONOMOUS_ACTIVE_STATUSES = ("pending", "running", "settling", "waiting_approval", "paused")
_LOCAL_ACTIVE_STATUSES = ("pending", "running", "settling")


def _now() -> float:
    return time.time()


# ---------------------------------------------------------------------------
# Process & file helpers
# ---------------------------------------------------------------------------

def _is_zombie(pid: int) -> bool:
    """POSIX: detect exited-but-not-yet-reaped processes (os.kill(pid, 0) still succeeds)."""
    if os.name == "nt":
        return False
    proc_root = Path("/proc")
    if proc_root.is_dir():
        try:
            raw = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return True  # /proc is present and the entry is gone -> process no longer exists
        except OSError:
            return False
        idx = raw.rfind(")")
        if idx != -1:
            state = raw[idx + 1:].strip()[:1]
            if state in ("Z", "X"):
                return True
        return False
    # macOS and other POSIX without /proc: ask ps for the process state.
    try:
        proc = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    state = (proc.stdout or "").strip()
    if proc.returncode != 0 and not state:
        return True
    return state.startswith("Z")


def is_pid_alive(pid: int | None) -> bool:
    """Cross-platform, side-effect free process liveness check (zombies count as dead)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return not _is_zombie(pid)
    except OSError:
        return False
    return not _is_zombie(pid)


def _terminate_pid(pid: int, *, hard: bool = False) -> None:
    if not is_pid_alive(pid):
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=15, check=False,
            )
        else:
            os.kill(pid, signal.SIGKILL if hard else signal.SIGTERM)
    except Exception:
        pass


def worker_root(home: Path) -> Path:
    return Path(home) / "worker"


def _status_path(home: Path) -> Path:
    return worker_root(home) / "worker.json"


def _lock_path(home: Path) -> Path:
    return worker_root(home) / "worker.lock"


def _stop_path(home: Path) -> Path:
    return worker_root(home) / "stop.request"


def worker_log_path(home: Path) -> Path:
    return worker_root(home) / "worker.log"


def client_log_path(home: Path, task_id: str) -> Path:
    return worker_root(home) / "tasks" / f"{task_id}.log"


def _claims_root(home: Path) -> Path:
    return worker_root(home) / "claims"


def _claim_path(home: Path, task_id: str) -> Path:
    return _claims_root(home) / f"{task_id}.json"


def _claim_lock_path(home: Path, task_id: str) -> Path:
    return _claims_root(home) / f"{task_id}.claim.lock"


def _read_json(path: Path) -> dict[str, Any] | None:
    from rill.core.fs import read_json_retry

    data = read_json_retry(path, default=None)
    return data if isinstance(data, dict) else None


def _src_root() -> str:
    return str(Path(__file__).resolve().parents[2])


def _norm_workspace(workdir: str | Path) -> str:
    try:
        return os.path.normcase(str(Path(workdir).expanduser().resolve()))
    except OSError:
        return os.path.normcase(str(workdir))


def append_worker_log(home: Path, message: str) -> None:
    path = worker_log_path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [worker pid={os.getpid()}] {message}\n")
    except OSError:
        pass


def read_worker_log(home: Path, *, lines: int = 200) -> list[str]:
    path = worker_log_path(home)
    if not path.is_file():
        return []
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return content[-max(1, int(lines)):]


# ---------------------------------------------------------------------------
# Status inspection
# ---------------------------------------------------------------------------

def read_worker_status(home: Path) -> dict[str, Any] | None:
    return _read_json(_status_path(home))


def worker_heartbeat_age(home: Path, now: float | None = None) -> float | None:
    st = read_worker_status(home)
    if not st or not isinstance(st.get("heartbeat_at"), (int, float)):
        return None
    return max(0.0, (now if now is not None else _now()) - float(st["heartbeat_at"]))


def _worker_alive(home: Path, *, now: float | None = None) -> tuple[dict[str, Any] | None, bool]:
    st = read_worker_status(home)
    if not st:
        return None, False
    if not is_pid_alive(st.get("pid")):
        return st, False
    stale = float(st.get("stale_after_s") or 30.0)
    age = worker_heartbeat_age(home, now)
    return st, age is not None and age <= stale


def worker_is_online(home: Path, *, now: float | None = None) -> bool:
    """True when a live daemon owns this RILL_HOME and is accepting new work."""
    st, alive = _worker_alive(home, now=now)
    return bool(alive and st is not None and st.get("state") not in ("stopping", "stopped"))


def _job_paths(home: Path) -> list[Path]:
    root = Path(home) / "tasks" / "jobs"
    if not root.is_dir():
        return []
    return sorted(root.glob("camp-*.json"), key=lambda p: (p.stat().st_mtime if p.exists() else 0.0, p.name))


def _pending_task_ids(home: Path) -> list[str]:
    from rill.service.store import TaskRegistryStore

    store = TaskRegistryStore(home=home)
    pending: list[str] = []
    for path in _job_paths(home):
        entry = store.get_entry(path.stem)
        if not entry or not entry.get("state_path"):
            continue
        try:
            if TaskLifecycleStore(Path(entry["state_path"])).load().status == "pending":
                pending.append(path.stem)
        except (OSError, ValueError):
            continue
    return pending


def _claim_is_live(claim: dict[str, Any] | None, now: float) -> bool:
    """A claim is live while its owning worker process is alive and heartbeating it."""
    if not claim or claim.get("state") not in ("claimed", "running"):
        return False
    if not is_pid_alive(claim.get("worker_pid")):
        return False
    hb = claim.get("heartbeat_at")
    if not isinstance(hb, (int, float)):
        return False
    stale = float(claim.get("stale_after_s") or 30.0)
    return now - float(hb) <= stale


def _live_claims(home: Path, now: float) -> list[dict[str, Any]]:
    claims: list[dict[str, Any]] = []
    root = _claims_root(home)
    if not root.is_dir():
        return claims
    for path in root.glob("*.json"):
        claim = _read_json(path)
        if _claim_is_live(claim, now):
            claims.append(claim or {})
    return claims


def worker_status(home: Path, *, now: float | None = None, include_budget: bool = True) -> dict[str, Any]:
    """Return a JSON-serialisable snapshot of the resident worker and its queue."""
    home = Path(home)
    ts = now if now is not None else _now()
    cfg = load_worker_config(home, strict=False)
    st, alive = _worker_alive(home, now=ts)
    st = st or {}
    accepting = worker_is_online(home, now=ts)
    age = worker_heartbeat_age(home, ts)
    pending = _pending_task_ids(home)
    if alive:
        state = "stopping" if st.get("state") in ("stopping", "stopped") else "running"
    else:
        state = "stopped" if st else "offline"
    out: dict[str, Any] = {
        "online": alive,
        "accepting": accepting,
        "state": state,
        "worker_id": st.get("worker_id"),
        "pid": st.get("pid"),
        "started_at": st.get("started_at"),
        "heartbeat_at": st.get("heartbeat_at"),
        "heartbeat_age_s": round(age, 2) if age is not None else None,
        "stale_after_s": st.get("stale_after_s") or cfg["worker"]["stale_after_s"],
        "active_tasks": st.get("active_tasks") or [],
        "active_count": len(st.get("active_tasks") or []),
        "queue_length": len(pending),
        "pending_tasks": pending,
        "max_concurrent_tasks": st.get("max_concurrent_tasks") or cfg["worker"]["max_concurrent_tasks"],
        "max_concurrent_tasks_per_workspace": (
            st.get("max_concurrent_tasks_per_workspace") or cfg["worker"]["max_concurrent_tasks_per_workspace"]
        ),
        "auto_recover": cfg["worker"]["auto_recover"],
        "max_retries": cfg["worker"]["max_retries"],
        "home": str(home),
        "log_path": str(worker_log_path(home)),
        "config_path": str(worker_config_path(home)),
        "config": cfg,
    }
    if include_budget:
        try:
            from rill.core.budget import GlobalBudgetLedger

            out["budget"] = GlobalBudgetLedger.from_home(home).summary(now=ts)
        except Exception:
            out["budget"] = None
    try:
        from rill.service.autostart import autostart_status

        out["autostart"] = autostart_status(home)
    except Exception:
        out["autostart"] = None
    return out


# ---------------------------------------------------------------------------
# Daemon process
# ---------------------------------------------------------------------------

@dataclass
class _Child:
    proc: Any  # subprocess.Popen for owned children; None for adopted live processes
    claim: dict[str, Any]
    log_fh: Any
    started_at: float
    adopted: bool = False


class WorkerDaemon:
    """Loop that claims queued autonomous jobs and spawns one worker process per task."""

    def __init__(self, home: Path | None = None, *, config: dict[str, Any] | None = None, secondary: bool = False) -> None:
        from rill.service.manager import RillService
        from rill.service.worker import AutomationQueue

        from rill.config.settings import get_rill_home

        self.home = Path(home) if home is not None else get_rill_home()
        self.config = config or load_worker_config(self.home)
        self.launch_id = os.environ.pop("RILL_WORKER_LAUNCH_ID", None)
        self.worker_id = f"wrk-{uuid.uuid4().hex[:10]}"
        self.secondary = bool(secondary)
        self.root = worker_root(self.home)
        self.root.mkdir(parents=True, exist_ok=True)
        _claims_root(self.home).mkdir(parents=True, exist_ok=True)
        self.service = RillService(home=self.home)
        self.queue = AutomationQueue(self.service)
        self.children: dict[str, _Child] = {}
        self._stop_evt = threading.Event()
        self.stopping = False
        self.started_at = _now()
        self._stop_deadline: float | None = None
        self._cancel_deadline: float | None = None
        self._kill_deadline: float | None = None
        self._cancel_sent = False
        self._startup_done = False
        self._last_heartbeat = 0.0
        self._retry_after: dict[str, float] = {}
        self._tick_count = 0
        self.scheduler: Any = None  # attached by PR15 (scheduled tasks) when available

    # ---- logging / status ------------------------------------------------
    def _log(self, message: str) -> None:
        append_worker_log(self.home, message)

    def _heartbeat_claims(self, now: float) -> None:
        stale = float(self.config["worker"]["stale_after_s"])
        for tid, child in list(self.children.items()):
            path = _claim_path(self.home, tid)
            claim = _read_json(path)
            if not claim or claim.get("state") not in ("claimed", "running"):
                continue
            claim.update({"worker_id": self.worker_id, "worker_pid": os.getpid(),
                          "heartbeat_at": now, "stale_after_s": stale})
            with contextlib.suppress(OSError):
                _atomic_write_json(path, claim)

    def _write_status(self, *, state: str | None = None) -> None:
        if self.secondary:
            return
        now = _now()
        active = [self._child_status(tid, child, now) for tid, child in self.children.items()]
        payload = {
            "worker_id": self.worker_id,
            "launch_id": self.launch_id,
            "pid": os.getpid(),
            "state": state or ("stopping" if self.stopping else "running"),
            "started_at": self.started_at,
            "heartbeat_at": now,
            "stale_after_s": self.config["worker"]["stale_after_s"],
            "heartbeat_interval_s": self.config["worker"]["heartbeat_interval_s"],
            "active_tasks": active,
            "max_concurrent_tasks": self.config["worker"]["max_concurrent_tasks"],
            "max_concurrent_tasks_per_workspace": self.config["worker"]["max_concurrent_tasks_per_workspace"],
            "version": 1,
        }
        from rill.core.fs import write_json_atomic

        write_json_atomic(_status_path(self.home), payload, indent=2)
        self._last_heartbeat = now

    def _child_status(self, task_id: str, child: _Child, now: float) -> dict[str, Any]:
        return {
            "task_id": task_id,
            "pid": child.claim.get("child_pid"),
            "workspace": child.claim.get("workspace"),
            "started_at": child.started_at,
            "elapsed_s": round(now - child.started_at, 1),
            "attempt": int(child.claim.get("attempts") or 1),
            "adopted": bool(child.adopted),
        }

    # ---- lifecycle -------------------------------------------------------
    def request_stop(self) -> None:
        self._stop_evt.set()

    def run(self) -> int:
        """Run until stopped; only one primary daemon publishes status per RILL_HOME.

        Secondary workers (``secondary=True``, e.g. started with ``RILL_WORKER_SECONDARY=1``)
        do not publish status or hold the primary lock; they cooperate through per-task
        claims and the global queue lock instead.
        """
        if self.secondary:
            return self._run_locked()
        try:
            with _cross_process_file_lock(_lock_path(self.home), timeout_s=0):
                return self._run_locked()
        except TimeoutError:
            self._log("another resident worker already owns this RILL_HOME; exiting")
            return 3

    def _run_locked(self) -> int:
        self._install_signals()
        stop_file = _stop_path(self.home)
        with contextlib.suppress(OSError):
            if stop_file.exists():
                stop_file.unlink()
        self._write_status(state="running")
        self._log(f"resident worker started (home={self.home}, concurrency={self.config['worker']['max_concurrent_tasks']})")
        try:
            while not self._stop_evt.is_set():
                try:
                    self.tick()
                except Exception as exc:  # keep the daemon alive; log for diagnosis
                    self._log(f"tick error: {type(exc).__name__}: {exc}")
                if self.stopping:
                    if self._stopping_complete():
                        break
                self._stop_evt.wait(float(self.config["worker"]["poll_interval_s"]))
            return 0
        finally:
            self._shutdown_cleanup()

    def _install_signals(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        def _handler(_signum: int, _frame: Any) -> None:
            self.stopping = True
            self._stop_evt.set()
        for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                with contextlib.suppress(ValueError, OSError):
                    signal.signal(sig, _handler)

    def _shutdown_cleanup(self) -> None:
        for tid, child in list(self.children.items()):
            if not child.adopted and child.proc is not None and child.proc.poll() is None:
                _terminate_pid(child.proc.pid, hard=True)
            with contextlib.suppress(Exception):
                if child.log_fh is not None:
                    child.log_fh.close()
        self.children.clear()
        if self.secondary:
            return
        st = read_worker_status(self.home)
        payload = dict(st or {})
        payload.update({
            "worker_id": self.worker_id,
            "pid": os.getpid(),
            "state": "stopped",
            "heartbeat_at": _now(),
            "active_tasks": [],
            "stopped_at": _now(),
        })
        with contextlib.suppress(OSError):
            _atomic_write_json(_status_path(self.home), payload)
        with contextlib.suppress(OSError):
            sf = _stop_path(self.home)
            if sf.is_file():
                sf.unlink()
        self._log("resident worker stopped")

    def _stopping_complete(self) -> bool:
        if not self.children:
            return True
        now = _now()
        if self._stop_deadline is None:
            self._stop_deadline = now + float(self.config["worker"]["shutdown_grace_s"])
            self._write_status(state="stopping")
            self._log(f"graceful stop requested; waiting for {len(self.children)} active task(s)")
            return False
        if now < self._stop_deadline:
            return False
        if not self._cancel_sent:
            self._cancel_sent = True
            self._cancel_deadline = now + float(self.config["worker"]["shutdown_cancel_wait_s"])
            for tid in list(self.children):
                self._request_cancel(tid, reason="worker_shutdown")
            self._log("grace period elapsed; requested worker_shutdown pause for active tasks")
            return False
        if self._cancel_deadline is not None and now < self._cancel_deadline:
            return False
        if self._kill_deadline is None:
            self._kill_deadline = now + 5.0
            for tid, child in list(self.children.items()):
                pid = child.claim.get("child_pid") or (child.proc.pid if child.proc is not None else 0)
                self._log(f"task {tid} did not stop in time; terminating child pid={pid}")
                _terminate_pid(int(pid or 0), hard=True)
            return False
        return not self.children or now >= self._kill_deadline

    def _request_cancel(self, task_id: str, *, reason: str) -> None:
        entry = self.service.store.get_entry(task_id)
        if not entry or not entry.get("state_path"):
            return
        from rill.core.lifecycle import cancel_request_path_for, write_cancel_request

        with contextlib.suppress(Exception):
            write_cancel_request(cancel_request_path_for(Path(entry["state_path"])), task_id=task_id, reason=reason)

    # ---- one tick --------------------------------------------------------
    def tick(self) -> None:
        now = _now()
        self._tick_count += 1
        if not self._startup_done:
            self._startup_recovery(now)
            self._startup_done = True
        if _stop_path(self.home).is_file() and not self.stopping:
            self.stopping = True
            self._log("stop.request detected")
        self._reap_children(now)
        self._heartbeat_claims(now)
        if self.stopping:
            self._write_status(state="stopping")
            return
        if self.scheduler is None:
            try:
                from rill.service.scheduler import Scheduler

                self.scheduler = Scheduler(self.home, service=self.service, queue=self.queue, defer_launch=True)
            except Exception as exc:  # pragma: no cover - defensive
                self._log(f"scheduler unavailable: {exc}")
                self.scheduler = False
        if self.scheduler:
            try:
                self.scheduler.tick(now)
            except Exception as exc:  # noqa: BLE001 - one bad tick must not stop the worker
                self._log(f"scheduler tick error: {type(exc).__name__}: {exc}")
        self._run_due_retries(now)
        self._claim_and_launch(now)
        if now - self._last_heartbeat >= float(self.config["worker"]["heartbeat_interval_s"]) or self._tick_count <= 2:
            self._write_status(state="running")

    # ---- startup recovery --------------------------------------------------
    def _startup_recovery(self, now: float) -> None:
        """Reconcile jobs left behind by a previous daemon/child generation.

        Never silently replays an interrupted action: tasks that were mid-flight are
        paused for explicit review; live children are adopted and monitored.
        """
        store = self.service.store
        for path in _job_paths(self.home):
            tid = path.stem
            entry = store.get_entry(tid)
            if not entry or not entry.get("state_path"):
                continue
            lc = TaskLifecycleStore(Path(entry["state_path"]))
            try:
                rec = lc.load()
            except (OSError, ValueError):
                continue
            claim = _read_json(_claim_path(self.home, tid))
            if rec.status in ("running", "settling"):
                if _claim_is_live(claim, now) and claim and claim.get("worker_id") != self.worker_id:
                    continue  # owned by another live worker; it will reap/heartbeat it
                child_pid = int(claim.get("child_pid") or 0) if claim else 0
                if child_pid and is_pid_alive(child_pid):
                    ws = str(rec.workdir)
                    fake = _Child(
                        proc=None,
                        claim={"task_id": tid, "child_pid": child_pid, "workspace": ws,
                               "attempts": int(claim.get("attempts") or 1) if claim else 1},
                        log_fh=None,
                        started_at=float(rec.started_at or now),
                        adopted=True,
                    )
                    self.children[tid] = fake
                    self._heartbeat_claims(now)
                    self._log(f"adopted live child pid={child_pid} for task {tid}")
                else:
                    with contextlib.suppress(Exception):
                        lc.transition(
                            "paused", expected=rec.status,
                            reason="后台进程已中断，请核对工作区后再恢复。",
                            summary_update={"recovery_reason": "worker_interrupted"},
                        )
                        store.sync_record(lc.load())
                        self._log(f"task {tid} was interrupted in {rec.status}; marked paused")
                        self._mark_claim_exited(tid, exit_code=None, error="worker_interrupted")
            elif (rec.status in ("failed", "paused") and rec.started_at is None
                  and claim and claim.get("state") == "retry_scheduled"
                  and self.config["worker"]["auto_recover"]):
                from rill.service.recovery import load_retry_state

                retry = load_retry_state(lc.path)
                due = retry.get("next_retry_at")
                if due is not None and 0 < retry["attempts"] <= self.config["worker"]["max_retries"]:
                    self._retry_after[tid] = float(due)
            elif rec.status == "pending" and not self.config["worker"]["auto_recover"]:
                # auto_recover=False: do not relaunch jobs left queued by an earlier daemon.
                if path.stat().st_mtime < self.started_at - 0.001:
                    with contextlib.suppress(Exception):
                        lc.transition("paused", expected="pending",
                                      reason="自动恢复已关闭；等待用户手动恢复。",
                                      summary_update={"recovery_reason": "auto_recover_disabled"})
                        store.sync_record(lc.load())
                        self._log(f"task {tid} left pending by previous session; paused (auto_recover=false)")
        self._write_status(state="running")

    # ---- children ----------------------------------------------------------
    def _reap_children(self, now: float) -> None:
        for tid, child in list(self.children.items()):
            if child.adopted:
                alive = is_pid_alive(int(child.claim.get("child_pid") or 0))
                if alive:
                    continue
                self.children.pop(tid, None)
                self._after_exit(tid, None)
                continue
            code = child.proc.poll()
            if code is None:
                continue
            self.children.pop(tid, None)
            with contextlib.suppress(Exception):
                if child.log_fh is not None:
                    child.log_fh.close()
            self._after_exit(tid, int(code))

    def _after_exit(self, task_id: str, exit_code: int | None) -> None:
        entry = self.service.store.get_entry(task_id)
        state_path = Path(entry["state_path"]) if entry and entry.get("state_path") else None
        if state_path is None:
            self._log(f"task {task_id} exited ({exit_code}) but has no lifecycle state")
            return
        lc = TaskLifecycleStore(state_path)
        try:
            rec = lc.load()
        except (OSError, ValueError) as exc:
            self._log(f"task {task_id}: cannot read state ({exc})")
            return
        if rec.status in ("running", "settling"):
            with contextlib.suppress(Exception):
                reason = ("worker 正在关闭，任务已暂停；请核对工作区后再恢复。" if self.stopping
                          else "任务进程异常退出，请核对工作区后再恢复。")
                lc.transition(
                    "paused", expected=rec.status, reason=reason,
                    summary_update={"recovery_reason": "worker_shutdown" if self.stopping else "child_exited",
                                    "last_exit_code": exit_code},
                )
                self.service.store.sync_record(lc.load())
                rec = lc.load()
        self._mark_claim_exited(task_id, exit_code=exit_code, error=rec.status_reason or "")
        attempt = None if self.stopping else self._schedule_retry_if_safe(task_id, rec, exit_code, state_path)
        self._log(
            f"task {task_id} child exited code={exit_code} status={rec.status}"
            + (f" retry_at=+{attempt:.0f}s" if attempt else "")
        )

    def _mark_claim_exited(self, task_id: str, *, exit_code: int | None, error: str) -> None:
        path = _claim_path(self.home, task_id)
        claim = _read_json(path)
        if not claim:
            return
        claim.update({
            "state": "exited",
            "exit_code": exit_code,
            "last_error": error[:500],
            "exited_at": _now(),
            "child_pid": None,
        })
        with contextlib.suppress(OSError):
            _atomic_write_json(path, claim)

    # ---- retry policy ------------------------------------------------------
    def _schedule_retry_if_safe(self, task_id: str, rec: Any, exit_code: int | None, state_path: Path) -> float | None:
        from rill.service import recovery

        cfg = self.config["worker"]
        if rec.status == "stopped" or rec.status not in ("paused", "failed"):
            return None  # user stop / waiting / running states are never auto-retried
        retry_state = recovery.load_retry_state(state_path)
        view = recovery.classify_task_outcome(rec, retry_state)
        kind = str(view["category"])
        summary = getattr(rec, "summary", {}) or {}
        last = retry_state.get("last_failure") if isinstance(retry_state.get("last_failure"), dict) else None
        message = str((last or {}).get("message") or getattr(rec, "status_reason", "") or view["label"])
        # Classification of an interrupted run is explicit; never auto replay it.
        if kind == "worker_interrupted":
            state = recovery.record_failure(
                state_path, task_id=task_id, kind=kind, message=message, retryable=False,
                auto_retry=False, exit_code=exit_code, raw_status=str(summary.get("raw_status") or ""),
                stop_reason=str(summary.get("stop_reason") or ""),
            )
            self._log(f"task {task_id}: {kind}; manual review required (attempts={state['attempts']})")
            return None
        if not cfg["auto_recover"] or int(cfg["max_retries"]) <= 0:
            recovery.record_failure(
                state_path, task_id=task_id, kind=kind, message=message, retryable=view["retryable"],
                auto_retry=False, exit_code=exit_code, raw_status=str(summary.get("raw_status") or ""),
                stop_reason=str(summary.get("stop_reason") or ""),
            )
            return None
        decision = recovery.decide_retry(
            kind, int(retry_state.get("attempts") or 0), cfg,
            started=getattr(rec, "started_at", None) is not None,
        )
        now = _now()
        delay = decision.get("delay_s")
        next_at = (now + float(delay)) if decision.get("auto_retry") and delay is not None else None
        if not decision.get("auto_retry") and decision.get("reason"):
            message = f"{message}；{decision['reason']}"
        recovery.record_failure(
            state_path, task_id=task_id, kind=kind, message=message,
            retryable=bool(decision["retryable"]), auto_retry=bool(decision["auto_retry"]),
            delay_s=delay, next_retry_at=next_at, exit_code=exit_code,
            raw_status=str(summary.get("raw_status") or ""), stop_reason=str(summary.get("stop_reason") or ""),
            now=now,
        )
        claim_path = _claim_path(self.home, task_id)
        with contextlib.suppress(TimeoutError, OSError):
            with _cross_process_file_lock(_claim_lock_path(self.home, task_id), timeout_s=0):
                claim = _read_json(claim_path) or {}
                claim["retry_at"] = next_at
                claim["state"] = "retry_scheduled" if next_at else ("failed" if rec.status == "failed" else "exited")
                claim["last_error"] = message[:500]
                _atomic_write_json(claim_path, claim)
        if next_at is not None:
            self._retry_after[task_id] = next_at
            self._log(f"task {task_id}: {kind}; auto retry scheduled in {delay}s "
                      f"(attempt {retry_state['attempts'] + 1}/{cfg['max_retries']})")
        else:
            self._log(f"task {task_id}: {kind}; no auto retry ({decision['reason']})")
        return float(delay) if next_at is not None else None

    def _run_due_retries(self, now: float) -> None:
        for task_id, due in list(self._retry_after.items()):
            if now < due:
                continue
            self._retry_after.pop(task_id, None)
            claim_path = _claim_path(self.home, task_id)
            claim = _read_json(claim_path)
            if not claim or claim.get("state") != "retry_scheduled":
                continue
            entry = self.service.store.get_entry(task_id)
            if not entry or not entry.get("state_path"):
                continue
            state_path = Path(entry["state_path"])
            rec = TaskLifecycleStore(state_path).load()
            # User may have stopped/paused/changed the task since scheduling.
            if rec.status not in ("paused", "failed") or rec.started_at is not None:
                continue
            if not self.config["worker"]["auto_recover"] or self.config["worker"].get("max_retries", 0) <= 0:
                continue
            try:
                self.queue.resume(task_id, automatic=True)
                self._log(f"auto retry {task_id} attempt={claim.get('attempts')}")
            except Exception as exc:
                from rill.service import recovery

                claim["retry_at"] = None
                claim["last_error"] = f"retry failed: {exc}"[:500]
                _atomic_write_json(claim_path, claim)
                state = recovery.load_retry_state(state_path)
                state["next_retry_at"] = None
                recovery.save_retry_state(state_path, state)
                self._log(f"auto retry {task_id} rejected: {exc}")

    # ---- claiming ----------------------------------------------------------
    def _claim_and_launch(self, now: float) -> None:
        cfg = self.config["worker"]
        max_total = int(cfg["max_concurrent_tasks"])
        max_ws = int(cfg["max_concurrent_tasks_per_workspace"])
        store = self.service.store
        for job_path in _job_paths(self.home):
            tid = job_path.stem
            if tid in self.children:
                continue
            entry = store.get_entry(tid)
            if not entry or not entry.get("state_path"):
                continue
            try:
                rec = TaskLifecycleStore(Path(entry["state_path"])).load()
            except (OSError, ValueError):
                continue
            if rec.status != "pending":
                continue
            claim_path = _claim_path(self.home, tid)
            existing = _read_json(claim_path)
            if _claim_is_live(existing, now):
                continue
            if existing and existing.get("state") == "retry_scheduled" and float(existing.get("retry_at") or 0) > now:
                continue
            try:
                # The global queue lock makes "count live claims + write claim" atomic
                # across all cooperating workers, so concurrency limits hold exactly.
                with _cross_process_file_lock(self.root / "queue.lock", timeout_s=0.5):
                    live = _live_claims(self.home, now)
                    if len(live) >= max_total:
                        break
                    ws_key = _norm_workspace(rec.workdir)
                    if sum(1 for c in live if _norm_workspace(c.get("workspace") or "") == ws_key) >= max_ws:
                        continue
                    if _claim_is_live(_read_json(claim_path), now):
                        continue
                    rec = TaskLifecycleStore(Path(entry["state_path"])).load()
                    if rec.status != "pending":
                        continue
                    attempts = int((existing or {}).get("attempts") or 0) + 1
                    claim = {
                        "task_id": tid,
                        "worker_id": self.worker_id,
                        "worker_pid": os.getpid(),
                        "child_pid": None,
                        "claimed_at": now,
                        "heartbeat_at": now,
                        "stale_after_s": float(cfg["stale_after_s"]),
                        "attempts": attempts,
                        "workspace": str(Path(rec.workdir).resolve()),
                        "state": "claimed",
                        "retry_at": None,
                    }
                    _atomic_write_json(claim_path, claim)
            except TimeoutError:
                continue
            child = self._spawn(tid, claim)
            if child is None:
                continue
            self.children[tid] = child
            claim = dict(claim)
            claim.update({"state": "running", "child_pid": child.proc.pid,
                          "heartbeat_at": _now(), "stale_after_s": float(cfg["stale_after_s"])})
            with contextlib.suppress(OSError):
                _atomic_write_json(claim_path, claim)
            child.claim = claim
            self._log(f"claimed {tid} attempt={attempts} pid={child.proc.pid}")

    def _spawn(self, task_id: str, claim: dict[str, Any]) -> _Child | None:
        env = dict(os.environ, RILL_HOME=str(Path(self.home).resolve()))
        env["PYTHONPATH"] = _src_root()
        options: dict[str, Any] = {}
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            options["start_new_session"] = True
        log_path = client_log_path(self.home, task_id)
        sess_dir = Path(self.queue._state(task_id).load().session_dir)
        launch_round, stderr_path = self.queue._next_stderr_log(sess_dir)
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fh = log_path.open("ab")
        except OSError:
            log_fh = None
        try:
            with stderr_path.open("ab") as stderr_fh:
                proc = subprocess.Popen(
                    [sys.executable, "-m", "rill.service.worker", task_id],
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh if log_fh is not None else subprocess.DEVNULL,
                    stderr=stderr_fh,
                    cwd=_src_root(),
                    env=env,
                    **options,
                )
            claim.update(launch_round=launch_round, stderr_log=str(stderr_path))
        except OSError as exc:
            if log_fh is not None:
                with contextlib.suppress(Exception):
                    log_fh.close()
            self._log(f"failed to spawn worker for {task_id}: {exc}")
            entry = self.service.store.get_entry(task_id)
            if entry and entry.get("state_path"):
                lc = TaskLifecycleStore(Path(entry["state_path"]))
                with contextlib.suppress(Exception):
                    rec, _ = lc.transition("failed", expected="pending", reason=f"Worker failed to start: {exc}")
                    self.service.store.sync_record(rec)
            self._mark_claim_exited(task_id, exit_code=None, error=f"spawn failed: {exc}")
            return None
        return _Child(proc=proc, claim=claim, log_fh=log_fh, started_at=_now())


# ---------------------------------------------------------------------------
# Process control helpers (used by CLI and Workbench)
# ---------------------------------------------------------------------------

def _cleanup_stale_stop_request(home: Path) -> None:
    sf = _stop_path(home)
    if sf.is_file() and not worker_is_online(home):
        with contextlib.suppress(OSError):
            sf.unlink()


def start_worker(
    home: Path | None = None,
    *,
    config: dict[str, Any] | None = None,
    foreground: bool = False,
    dry_run: bool = False,
    wait_s: float = 12.0,
) -> dict[str, Any]:
    """Start the resident worker (detached by default) and wait for its first heartbeat."""
    from rill.config.settings import get_rill_home

    base = Path(home) if home is not None else get_rill_home()
    cfg = config or load_worker_config(base)
    if worker_is_online(base):
        return {"ok": True, "already_running": True, "status": worker_status(base)}
    _cleanup_stale_stop_request(base)
    if dry_run:
        import sys as _sys

        return {
            "ok": True,
            "dry_run": True,
            "command": [_sys.executable, "-m", "rill.service.daemon"],
            "env": {"RILL_HOME": str(Path(base).resolve()), "PYTHONPATH": _src_root()},
            "log_path": str(worker_log_path(base)),
        }
    if foreground:
        return {"ok": True, "foreground": True, "exit_code": WorkerDaemon(base, config=cfg).run()}
    # A Windows venv launcher may be the parent of the interpreter writing the heartbeat.
    launch_id = uuid.uuid4().hex
    env = dict(os.environ, RILL_HOME=str(Path(base).resolve()), RILL_WORKER_LAUNCH_ID=launch_id)
    env["PYTHONPATH"] = _src_root()
    options: dict[str, Any] = {}
    if os.name == "nt":
        options["creationflags"] = (
            subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "DETACHED_PROCESS", 0)
        )
    else:
        options["start_new_session"] = True
    log_path = worker_log_path(base)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab") as log_fh:
        proc = subprocess.Popen(
            [sys.executable, "-m", "rill.service.daemon"],
            stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT,
            cwd=_src_root(), env=env, close_fds=True, **options,
        )
    deadline = _now() + float(wait_s)
    while _now() < deadline:
        if proc.poll() is not None:
            tail = "\n".join(read_worker_log(base, lines=8))
            return {"ok": False, "error": f"worker exited early with code {proc.returncode}", "log_tail": tail}
        st = read_worker_status(base)
        if st and st.get("launch_id") == launch_id and worker_is_online(base):
            return {"ok": True, "started": True, "pid": st["pid"], "status": worker_status(base)}
        time.sleep(0.05)
    return {"ok": False, "error": "worker did not report a heartbeat in time", "pid": proc.pid}


def request_worker_stop(home: Path, *, grace_s: float | None = None) -> dict[str, Any]:
    base = Path(home)
    write = {
        "requested_at": _now(),
        "grace_s": grace_s,
        "requested_by": os.getpid(),
    }
    _atomic_write_json(_stop_path(base), write)
    return write


def stop_worker(
    home: Path | None = None,
    *,
    timeout_s: float | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Stop the resident worker. Graceful stop waits for active tasks; force kills the daemon only."""
    from rill.config.settings import get_rill_home

    base = Path(home) if home is not None else get_rill_home()
    st = read_worker_status(base)
    if not worker_is_online(base):
        _cleanup_stale_stop_request(base)
        return {"ok": True, "stopped": False, "reason": "not_running", "status": worker_status(base)}
    pid = int(st.get("pid") or 0)
    if force:
        # Ask politely first, then hard-kill so a forced stop never waits for the grace period.
        _terminate_pid(pid)
        deadline = _now() + 1.0
        while _now() < deadline and is_pid_alive(pid):
            time.sleep(0.05)
        if is_pid_alive(pid):
            _terminate_pid(pid, hard=True)
            deadline = _now() + 5.0
            while _now() < deadline and is_pid_alive(pid):
                time.sleep(0.05)
        with contextlib.suppress(OSError):
            _stop_path(base).unlink()
        return {"ok": not is_pid_alive(pid), "stopped": not is_pid_alive(pid), "forced": True, "pid": pid}
    cfg = load_worker_config(base, strict=False)
    with contextlib.suppress(OSError):
        _atomic_write_json(_stop_path(base), {"requested_at": _now(), "requested_by": os.getpid(), "force": False})
    if timeout_s is None:
        timeout_s = (
            float(cfg["worker"]["shutdown_grace_s"]) + float(cfg["worker"]["shutdown_cancel_wait_s"]) + 15.0
        )
    deadline = _now() + float(timeout_s)
    while _now() < deadline:
        if not is_pid_alive(pid):
            with contextlib.suppress(OSError):
                _stop_path(base).unlink()
            return {"ok": True, "stopped": True, "forced": False, "pid": pid, "status": worker_status(base)}
        time.sleep(0.05)
    _terminate_pid(pid, hard=True)
    with contextlib.suppress(OSError):
        _stop_path(base).unlink()
    return {"ok": True, "stopped": True, "forced": True, "pid": pid, "reason": "timeout"}


def restart_worker(home: Path | None = None, **kwargs: Any) -> dict[str, Any]:
    stop = stop_worker(home, timeout_s=kwargs.pop("stop_timeout_s", None))
    started = start_worker(home, **kwargs)
    return {"ok": bool(started.get("ok")), "stop": stop, "start": started}


def main(argv: list[str] | None = None) -> int:
    """Entry point for `python -m rill.service.daemon`."""
    from rill.config.settings import get_rill_home

    home = get_rill_home()
    secondary = os.environ.get("RILL_WORKER_SECONDARY", "").strip().lower() in ("1", "true", "yes")
    daemon = WorkerDaemon(home, secondary=secondary)
    return daemon.run()


if __name__ == "__main__":
    sys.exit(main())
