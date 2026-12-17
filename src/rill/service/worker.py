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

    def worker_online(self) -> bool:
        """True when a resident worker daemon owns this RILL_HOME and accepts jobs."""
        from rill.service.daemon import worker_is_online

        return worker_is_online(self.service.store.home)

    def _dispatch(self, task_id: str, *, defer: bool = False) -> dict:
        """Hand a pending job to a resident worker when one is online (or ``defer`` is set),
        else launch it now."""
        if defer or self.worker_online():
            return {"task_id": task_id, "status": "pending", "queued": True, "worker": True}
        return self._launch(task_id)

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

        # Publish a live claim while the child starts so resident workers never double-claim
        # the same job in the window before the child transitions the task to `running`.
        from rill.service.daemon import _claim_lock_path, _claim_path

        claim = {
            "task_id": task_id,
            "worker_id": f"direct-{os.getpid()}",
            "worker_pid": child.pid,
            "child_pid": child.pid,
            "claimed_at": round(time.time(), 3),
            "heartbeat_at": round(time.time(), 3),
            "stale_after_s": 120.0,
            "attempts": 1,
            "workspace": str(self._state(task_id).load().workdir),
            "state": "running",
        }
        try:
            with _cross_process_file_lock(_claim_lock_path(self.home, task_id), timeout_s=2.0):
                self._write_json(_claim_path(self.home, task_id), claim)
        except Exception:
            pass

        def reap() -> None:
            code = child.wait()
            try:
                with _cross_process_file_lock(_claim_lock_path(self.home, task_id), timeout_s=2.0):
                    existing = self._read_json(_claim_path(self.home, task_id)) or {}
                    if existing.get("child_pid") == child.pid:
                        existing.update({"state": "exited", "exit_code": code, "child_pid": None,
                                         "exited_at": round(time.time(), 3)})
                        self._write_json(_claim_path(self.home, task_id), existing)
            except Exception:
                pass
            if code == 0:
                return
            # A crash or import error must not leave a live-looking task until restart.
            tail = self._tail_last_line(stderr_log)
            reason = f"后台进程意外退出 (rc={code})：{tail}" if tail else f"后台进程意外退出 (rc={code})，请检查工作区后再恢复。"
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

    @property
    def home(self) -> Path:
        return self.service.store.home

    @staticmethod
    def _read_json(path: Path):
        import json as _json

        try:
            return _json.loads(path.read_text(encoding="utf-8"))
        except (OSError, _json.JSONDecodeError):
            return None

    @staticmethod
    def _write_json(path: Path, data) -> None:
        _atomic_write_json(path, data)

    def enqueue(self, req: TaskRequest, *, defer: bool = False) -> dict:
        if req.kind != "campaign" or req.interaction_mode != "autonomous" or req.resume:
            raise ValueError("请通过原任务的恢复入口继续执行。")
        plan = self.service._prepare_task_plan(req, prevalidate_provider=True)
        cfg = plan.exec_cfg
        # Persist resolved settings, never a model credential or an environment snapshot.
        pinned = replace(req, workdir=cfg.workdir, out_dir=plan.sess_dir, resume=True,
                         profile=cfg.profile, mode=cfg.mode, provider=cfg.provider_preset,
                         model=cfg.model, effort=cfg.reasoning_effort, sandbox=cfg.sandbox,
                         airgap=cfg.docker_egress_allowlist is not None, docker_image=cfg.docker_image,
                         max_total_cost=cfg.max_total_cost_usd if cfg.max_total_cost_usd is not None else "unlimited",
                         max_wall_s=cfg.max_total_wall_s if cfg.max_total_wall_s is not None else "unlimited",
                         memory_path=req.memory_path.resolve() if req.memory_path else None)
        path = self._path(plan.task_id)
        self.service._commit_task_context(plan, queued=True)
        try:
            _atomic_write_json(path, json.loads(json.dumps(asdict(pinned), default=str)))
        except OSError:
            self._transition(plan.task_id, "pending", "failed", "Could not persist job")
            raise
        return self._dispatch(plan.task_id, defer=defer)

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

    def resume(self, task_id: str, *, automatic: bool = False) -> dict:
        path = self._path(task_id)
        if not path.is_file():
            raise ValueError("找不到可恢复的自动化任务。")
        from rill.core.budget import GlobalBudgetLedger

        budget_summary = GlobalBudgetLedger.from_home(self.service.store.home).summary()
        if budget_summary.get("exhausted"):
            raise ValueError(
                f"全局预算已耗尽（{budget_summary.get('exhausted_reason')}），"
                "等待额度重置或提高预算后再恢复；重启不会重置已消费预算。"
            )
        try:
            with _cross_process_file_lock(path.with_suffix(".lock"), timeout_s=0):
                state = self._state(task_id)
                rec = state.load()
                if rec.status not in ("paused", "blocked", "failed", "stopped"):
                    raise InvalidTransitionError("当前任务不能恢复。")
                if automatic and (rec.started_at is not None or rec.status not in ("failed", "paused")):
                    raise InvalidTransitionError("任务已经执行或已停止，不能自动重试。")
                plan = self._plan(task_id)
                checkpoint = plan.meta_dir / "campaign_state.json"
                if checkpoint.is_file():
                    try:
                        saved = json.loads(checkpoint.read_text(encoding="utf-8"))
                    except (OSError, ValueError) as exc:
                        raise ValueError(f"检查点损坏，无法恢复：{checkpoint} ({exc})") from exc
                    if not isinstance(saved, dict) or not isinstance(saved.get("waves"), list):
                        raise ValueError(f"检查点格式无效，无法恢复：{checkpoint}")
                    cfg = plan.exec_cfg
                    if ((cfg.max_waves is not None and len(saved["waves"]) >= cfg.max_waves) or
                            (cfg.max_total_wall_s is not None and
                             cfg.max_total_wall_s - saved.get("elapsed_total_s", 0) < 90) or
                            (cfg.max_total_cost_usd is not None and cfg.max_total_cost_usd > 0 and
                             saved.get("total_parent_cost", 0) >= cfg.max_total_cost_usd)):
                        raise ValueError("已达到原执行上限，请核对已交付内容后新建任务并重新授权预算。")
                clear_cancel_request(cancel_request_path_for(state.path))
                from rill.service import recovery

                if automatic:
                    retry = recovery.load_retry_state(state.path)
                    if retry.get("next_retry_at") is None:
                        raise InvalidTransitionError("自动重试已失效。")
                    retry["next_retry_at"] = None
                    recovery.save_retry_state(state.path, retry)
                else:
                    recovery.clear_retry_state(state.path)
                self._transition(task_id, rec.status, "pending", "Automatic retry" if automatic else "Resume requested")
        except TimeoutError as exc:
            raise InvalidTransitionError("后台任务正在运行或收尾，请稍后重试。") from exc
        return self._dispatch(task_id, defer=automatic)

    def recover(self, *, automatic: bool = False) -> list[str]:
        """Restart only unclaimed jobs. Never replay an interrupted action silently."""
        from rill.service.worker_config import load_worker_config

        # The resident daemon alone owns admission and workspace concurrency.
        if self.worker_online() or (automatic and not load_worker_config(self.home)["worker"]["auto_recover"]):
            return []
        relaunched = []
        for path in self.root.glob("camp-*.json"):
            task_id = path.stem
            with contextlib.suppress(TimeoutError, ValueError, OSError):
                with _cross_process_file_lock(path.with_suffix(".lock"), timeout_s=0):
                    status = self._state(task_id).load().status
                    if status in ("running", "settling"):
                        self._transition(task_id, status, "paused", "后台进程已中断，请核对工作区后再恢复。")
                    elif status == "pending":
                        result = self._dispatch(task_id)
                        if not result.get("queued"):
                            relaunched.append(task_id)
        return relaunched


if __name__ == "__main__":
    AutomationQueue(RillService()).run(sys.argv[1])
