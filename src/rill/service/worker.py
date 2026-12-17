"""Durable Workbench jobs. Each accepted job owns a separate process and OS lock."""
from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path

from rill.core.events import _cross_process_file_lock
from rill.core.lifecycle import (
    InvalidTransitionError, TaskLifecycleStore, cancel_request_path_for, clear_cancel_request,
)
from rill.service.manager import RillService, TaskRequest
from rill.service.store import _atomic_write_json


class AutomationQueue:
    def __init__(self, service: RillService):
        self.service = service
        self.root = service.store.tasks_root / "jobs"

    def _path(self, task_id: str) -> Path:
        if not task_id.startswith("camp-") or not task_id[5:].isalnum():
            raise ValueError("Invalid automation ID")
        return self.root / f"{task_id}.json"

    def _state(self, task_id: str) -> TaskLifecycleStore:
        entry = self.service.store.get_entry(task_id)
        if not entry or entry.get("interaction_mode") != "autonomous":
            raise ValueError("Unknown automation")
        return TaskLifecycleStore(Path(entry["state_path"]))

    def _transition(self, task_id: str, expected: str, target: str, reason: str) -> None:
        state = self._state(task_id)
        rec, prev = state.transition(target, expected=expected, reason=reason)
        self.service.store.sync_record(rec)
        bus = self.service._get_event_bus(task_id)
        bus.emit("task.status_changed", payload={"from": prev, "to": target, "reason": reason})
        if target == "failed":
            bus.emit("task.failed", payload={"reason": reason})

    @staticmethod
    def _next_stderr_log(sess_dir: Path) -> tuple[int, Path]:
        """Each launch/recovery gets its own stderr file so rounds do not mix."""
        meta_dir = sess_dir / "campaign_meta"
        meta_dir.mkdir(parents=True, exist_ok=True)
        rounds: list[int] = []
        for candidate in meta_dir.glob("worker.stderr.*.log"):
            match = re.fullmatch(r"worker\.stderr\.(\d+)\.log", candidate.name)
            if match:
                rounds.append(int(match.group(1)))
        launch_round = max(rounds, default=0) + 1
        return launch_round, meta_dir / f"worker.stderr.{launch_round}.log"

    @staticmethod
    def _tail_last_line(path: Path, *, max_bytes: int = 8192, max_chars: int = 200) -> str:
        """Read only a bounded tail of the current launch's stderr log."""
        try:
            with path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - max_bytes))
                chunk = fh.read().decode("utf-8", errors="replace")
        except OSError:
            return ""
        lines = [line.strip() for line in chunk.splitlines() if line.strip()]
        return lines[-1][:max_chars] if lines else ""

    def _launch(self, task_id: str) -> dict:
        home = self.service.store.home.resolve()
        options = {}
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            options["start_new_session"] = True
        env = dict(os.environ, RILL_HOME=str(home))
        # Support both installed wheels and a checkout started with PYTHONPATH=src without clobbering existing entries.
        src_root = str(Path(__file__).resolve().parents[2])
        existing_pp = env.get("PYTHONPATH", "").strip()
        env["PYTHONPATH"] = f"{src_root}{os.pathsep}{existing_pp}" if existing_pp else src_root
        sess_dir = Path(self._state(task_id).load().session_dir)
        launch_round, stderr_log = self._next_stderr_log(sess_dir)
        stderr_fh = None
        try:
            stderr_fh = open(stderr_log, "ab")
            child = subprocess.Popen(
                [sys.executable, "-m", "rill.service.worker", task_id],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr_fh,
                cwd=src_root, env=env, **options,
            )
        except OSError as exc:
            self._transition(task_id, "pending", "failed", "Worker failed to start")
            raise ValueError("无法启动后台进程。") from exc
        finally:
            if stderr_fh is not None:
                stderr_fh.close()
        def reap() -> None:
            rc = child.wait()
            if rc == 0:
                return
            # A crash or import error must not leave a live-looking task until restart.
            tail = self._tail_last_line(stderr_log)
            reason = f"后台进程意外退出 (rc={rc})：{tail}" if tail else f"后台进程意外退出 (rc={rc})，请检查工作区后再恢复。"
            with contextlib.suppress(OSError, ValueError):
                with _cross_process_file_lock(self._path(task_id).with_suffix(".lock"), timeout_s=0):
                    status = self._state(task_id).load().status
                    if status in ("pending", "running", "settling"):
                        self._transition(task_id, status, "paused", reason)
        threading.Thread(target=reap, daemon=True).start()
        return {
            "task_id": task_id,
            "status": "pending",
            "session_dir": str(sess_dir),
            "launch_round": launch_round,
            "stderr_log": str(stderr_log),
        }

    def enqueue(self, req: TaskRequest) -> dict:
        if req.kind != "campaign" or req.interaction_mode != "autonomous" or req.resume:
            raise ValueError("请通过原任务的恢复入口继续执行。")
        plan = self.service._prepare_task_plan(req, prevalidate_provider=True)
        cfg = plan.exec_cfg
        # Persist resolved settings, never a model credential or an environment snapshot.
        pinned = replace(req, workdir=cfg.workdir, out_dir=plan.sess_dir, resume=True,
                         profile=cfg.profile, mode=cfg.mode, provider=cfg.provider_preset,
                         model=cfg.model, effort=cfg.reasoning_effort, sandbox=cfg.sandbox,
                         airgap=cfg.docker_egress_allowlist is not None, docker_image=cfg.docker_image,
                         max_total_cost=cfg.max_total_cost_usd, max_wall_s=cfg.max_total_wall_s,
                         memory_path=req.memory_path.resolve() if req.memory_path else None)
        path = self._path(plan.task_id)
        self.service._commit_task_context(plan, queued=True)
        try:
            _atomic_write_json(path, json.loads(json.dumps(asdict(pinned), default=str)))
        except OSError:
            self._transition(plan.task_id, "pending", "failed", "Could not persist job")
            raise
        return self._launch(plan.task_id)

    def _plan(self, task_id: str):
        data = json.loads(self._path(task_id).read_text(encoding="utf-8"))
        for key in ("workdir", "out_dir", "session_dir", "memory_path"):
            if data.get(key):
                data[key] = Path(data[key])
        req = TaskRequest(**data)
        if req.interaction_mode != "autonomous" or req.kind != "campaign" or not req.resume:
            raise ValueError("Invalid job")
        plan = self.service._prepare_task_plan(req, prevalidate_provider=True)
        if plan.task_id != task_id or not plan.is_resume:
            raise ValueError("Job and checkpoint do not match")
        return plan

    def run(self, task_id: str) -> None:
        with _cross_process_file_lock(self._path(task_id).with_suffix(".lock"), timeout_s=0):
            state = self._state(task_id)
            if state.load().status != "pending":
                return
            try:
                plan = self._plan(task_id)
                _, handle, cfg = self.service._commit_task_context(plan, queued=True)
                self.service._execute_handle(handle, cfg, queued=True)
            except Exception as exc:
                status = state.load().status
                if status in ("pending", "running", "settling"):
                    self._transition(task_id, status, "failed", f"Worker failed ({type(exc).__name__})")
                raise

    def resume(self, task_id: str) -> dict:
        path = self._path(task_id)
        if not path.is_file():
            raise ValueError("找不到可恢复的自动化任务。")
        try:
            with _cross_process_file_lock(path.with_suffix(".lock"), timeout_s=0):
                state = self._state(task_id)
                rec = state.load()
                if rec.status not in ("paused", "blocked", "failed", "stopped"):
                    raise InvalidTransitionError("当前任务不能恢复。")
                plan = self._plan(task_id)
                checkpoint = plan.meta_dir / "campaign_state.json"
                if checkpoint.is_file():
                    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
                    cfg = plan.exec_cfg
                    if (len(saved["waves"]) >= cfg.max_waves or
                            cfg.max_total_wall_s - saved.get("elapsed_total_s", 0) < 90 or
                            (cfg.max_total_cost_usd > 0 and saved.get("total_parent_cost", 0) >= cfg.max_total_cost_usd)):
                        raise ValueError("已达到原执行上限，请核对已交付内容后新建任务并重新授权预算。")
                clear_cancel_request(cancel_request_path_for(state.path))
                self._transition(task_id, rec.status, "pending", "Resume requested")
        except TimeoutError as exc:
            raise InvalidTransitionError("后台任务正在运行或收尾，请稍后重试。") from exc
        return self._launch(task_id)

    def recover(self) -> list[str]:
        """Restart only unclaimed jobs. Never replay an interrupted action silently."""
        relaunched = []
        for path in self.root.glob("camp-*.json"):
            task_id = path.stem
            with contextlib.suppress(TimeoutError, ValueError, OSError):
                with _cross_process_file_lock(path.with_suffix(".lock"), timeout_s=0):
                    status = self._state(task_id).load().status
                    if status in ("running", "settling"):
                        self._transition(task_id, status, "paused", "后台进程已中断，请核对工作区后再恢复。")
                    elif status == "pending":
                        self._launch(task_id)
                        relaunched.append(task_id)
        return relaunched


if __name__ == "__main__":
    AutomationQueue(RillService()).run(sys.argv[1])
