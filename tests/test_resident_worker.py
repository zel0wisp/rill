"""Resident worker daemon tests using real detached processes and an offline model server."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from _offline_model import FakeModelServer, register_model, task_status, wait_for

from rill.service import daemon as worker_daemon
from rill.service.daemon import is_pid_alive
from rill.service.manager import RillService, TaskRequest
from rill.service.worker import AutomationQueue
from rill.service.worker_config import DEFAULT_WORKER_SETTINGS, load_worker_config, save_worker_config


def _autonomous(ws: Path, *, task: str = "Write the report", max_waves: int = 2) -> TaskRequest:
    return TaskRequest(
        task=task, workdir=ws, provider="offline", profile="neutral",
        kind="campaign", interaction_mode="autonomous", sandbox="local",
        max_total_cost=0, delivery_checks=[{"kind": "human_review"}], max_waves=max_waves,
    )


def _enqueue_queued(home: Path, ws: Path, **kw) -> str:
    """Enqueue while a fence prevents the legacy direct launch (job stays pending for daemons)."""
    queue = AutomationQueue(RillService(home=home))
    orig = queue._launch
    queue._launch = lambda tid: {"task_id": tid, "status": "pending", "queued": True}  # type: ignore[method-assign]
    try:
        return queue.enqueue(_autonomous(ws, **kw))["task_id"]
    finally:
        queue._launch = orig  # type: ignore[method-assign]


def _write_cfg(home: Path, section: str, **changes) -> None:
    cfg = load_worker_config(home)
    cfg[section].update(changes)
    save_worker_config(home, cfg)


def _claim(home: Path, task_id: str) -> dict:
    path = home / "worker" / "claims" / f"{task_id}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _spawn_secondary(home: Path) -> subprocess.Popen:
    env = dict(os.environ, RILL_HOME=str(home), RILL_WORKER_SECONDARY="1",
               PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    return subprocess.Popen([sys.executable, "-m", "rill.service.daemon"], cwd=str(env["PYTHONPATH"]),
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL)


def test_workbench_closed_task_keeps_running(tmp_path: Path) -> None:
    """T01: an automation accepted in Workbench finishes after the UI server is gone."""
    pytest.importorskip("fastapi")
    pytest.importorskip("uvicorn")
    from rill.workbench.app import create_workbench_app
    from test_workbench_backend import _live_workbench_server

    home, ws = tmp_path / "home", tmp_path / "ws"
    with FakeModelServer(lambda _i, _b: {"content": "[CAMPAIGN_COMPLETE]", "sleep": 1.0}) as srv:
        register_model(home, ws, srv.url)
        worker = worker_daemon.start_worker(home)
        assert worker["ok"], worker
        try:
            svc = RillService(home=home)
            app = create_workbench_app(service=svc)
            with _live_workbench_server(app) as base:
                import requests

                res = requests.post(base + "/api/v1/tasks", json={
                    "task": "Write the report", "workdir": str(ws), "provider": "offline",
                    "kind": "campaign", "profile": "neutral", "interaction_mode": "autonomous",
                    "sandbox": "local", "max_total_cost": 0,
                    "delivery_checks": [{"kind": "human_review"}], "max_waves": 2,
                }, timeout=10)
                assert res.status_code == 201, res.text
                task_id = res.json()["task_id"]
            # UI server has exited; reset the server gate so the in-flight request can finish.
            srv.release()
            wait_for(lambda: task_status(home, task_id) == "waiting_approval", timeout=40,
                     message=f"task status={task_status(home, task_id)}")
        finally:
            worker_daemon.stop_worker(home, timeout_s=10)
    assert srv.count >= 1


def test_forced_worker_exit_task_recoverable(tmp_path: Path) -> None:
    """T02: killing daemon + child mid-run pauses the task; manual resume recovers it."""
    home, ws = tmp_path / "home", tmp_path / "ws"
    state = {"slow": True}

    def handler(_i: int, _b: dict) -> dict:
        if state["slow"]:
            return {"hang": True}
        return {"content": "[CAMPAIGN_COMPLETE]"}

    with FakeModelServer(handler) as srv:
        register_model(home, ws, srv.url)
        assert worker_daemon.start_worker(home)["ok"]
        try:
            task_id = _enqueue_queued(home, ws)
            # Daemon online: the real enqueue path queues to the daemon.
            wait_for(lambda: task_status(home, task_id) == "running", timeout=20)
            wait_for(lambda: srv.count >= 1, timeout=20)
            claim = wait_for(lambda: (_c := _claim(home, task_id)) and _c.get("child_pid") and _c,
                             timeout=10, message="child pid recorded")
            child_pid = int(claim["child_pid"])
            first_stderr = Path(claim["stderr_log"])
            assert first_stderr.name == "worker.stderr.1.log" and first_stderr.is_file()
            st = worker_daemon.read_worker_status(home)
            daemon_pid = int(st["pid"])
            worker_daemon.stop_worker(home, force=True)
            worker_daemon._terminate_pid(child_pid)
            wait_for(lambda: not is_pid_alive(daemon_pid) and not is_pid_alive(child_pid), timeout=10)
            assert task_status(home, task_id) == "running"  # stale on-disk state until recovery

            state["slow"] = False
            assert worker_daemon.start_worker(home)["ok"]
            wait_for(lambda: task_status(home, task_id) == "paused", timeout=20,
                     message=f"status={task_status(home, task_id)}")
            state_path = Path(RillService(home=home).store.get_entry(task_id)["state_path"])
            task_state = json.loads(state_path.read_text(encoding="utf-8"))
            assert "中断" in task_state["status_reason"]

            queued = AutomationQueue(RillService(home=home)).resume(task_id)
            assert queued.get("queued") is True
            wait_for(lambda: task_status(home, task_id) == "waiting_approval", timeout=40,
                     message=f"status={task_status(home, task_id)}")
            assert first_stderr.is_file()
            assert (first_stderr.parent / "worker.stderr.2.log").is_file()
        finally:
            srv.release()
            worker_daemon.stop_worker(home, timeout_s=10)
    assert srv.count >= 2


def test_two_workers_compete_without_double_execution(tmp_path: Path) -> None:
    """T03: two live workers race for the same pending job; only one executes it."""
    home, ws = tmp_path / "home", tmp_path / "ws"
    with FakeModelServer(lambda _i, _b: {"content": "[CAMPAIGN_COMPLETE]", "sleep": 1.2}) as srv:
        register_model(home, ws, srv.url)
        task_id = _enqueue_queued(home, ws)
        assert task_status(home, task_id) == "pending"
        procs = [_spawn_secondary(home), _spawn_secondary(home)]
        try:
            wait_for(lambda: task_status(home, task_id) == "waiting_approval", timeout=40,
                     message=f"status={task_status(home, task_id)}")
        finally:
            worker_daemon.request_worker_stop(home)
            for p in procs:
                try:
                    p.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    p.kill()
            for p in procs:
                assert p.poll() is not None
    assert srv.count == 1, "task must be executed exactly once"


def test_workspace_concurrency_limit_queues_second_task(tmp_path: Path) -> None:
    """T11: max_concurrent_tasks_per_workspace queues competing tasks instead of interleaving writes."""
    home, ws = tmp_path / "home", tmp_path / "ws"
    state = {"active": 0, "max_active": 0}
    lock = __import__("threading").Lock()

    def handler(_i: int, _b: dict) -> dict:
        with lock:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
        time.sleep(1.2)
        with lock:
            state["active"] -= 1
        return {"content": "[CAMPAIGN_COMPLETE]"}

    with FakeModelServer(handler) as srv:
        register_model(home, ws, srv.url)
        _write_cfg(home, "worker", max_concurrent_tasks=2, max_concurrent_tasks_per_workspace=1)
        assert worker_daemon.start_worker(home)["ok"]
        try:
            q = AutomationQueue(RillService(home=home))
            a = q.enqueue(_autonomous(ws, task="Task A"))["task_id"]
            b = q.enqueue(_autonomous(ws, task="Task B"))["task_id"]
            wait_for(lambda: task_status(home, a) == "waiting_approval" and task_status(home, b) == "waiting_approval",
                     timeout=60, message=f"a={task_status(home, a)} b={task_status(home, b)}")
        finally:
            worker_daemon.stop_worker(home, timeout_s=10)
    assert srv.count == 2
    assert state["max_active"] == 1


def test_graceful_worker_exit_leaves_paused_task_no_orphans(tmp_path: Path) -> None:
    """T20: graceful stop pauses the active task and leaves no orphan child processes."""
    home, ws = tmp_path / "home", tmp_path / "ws"
    with FakeModelServer(lambda _i, _b: {"hang": True}) as srv:
        register_model(home, ws, srv.url)
        _write_cfg(home, "worker", shutdown_grace_s=0.3, shutdown_cancel_wait_s=1.0)
        assert worker_daemon.start_worker(home)["ok"]
        try:
            task_id = _enqueue_queued(home, ws)
            wait_for(lambda: task_status(home, task_id) == "running", timeout=20)
            wait_for(lambda: srv.count >= 1, timeout=20)
            claim = wait_for(lambda: (_c := _claim(home, task_id)) and _c.get("child_pid") and _c, timeout=10)
            child_pid = int(claim["child_pid"])
            daemon_pid = int(worker_daemon.read_worker_status(home)["pid"])
            res = worker_daemon.stop_worker(home, timeout_s=15)
            assert res["ok"] and res["stopped"]
            wait_for(lambda: not is_pid_alive(daemon_pid) and not is_pid_alive(child_pid), timeout=10,
                     message="daemon or child still alive after graceful stop")
            assert task_status(home, task_id) == "paused"
            st = worker_daemon.worker_status(home)
            assert st["online"] is False and st["active_tasks"] == []
        finally:
            srv.release()
            worker_daemon.stop_worker(home, timeout_s=5, force=True)


def test_chat_tasks_stay_independent_of_background_scheduling(tmp_path: Path) -> None:
    """T15: ordinary interactive chat runs directly and is untouched by the resident worker."""
    home, ws = tmp_path / "home", tmp_path / "ws"
    with FakeModelServer(lambda _i, _b: {"content": "Hello from the offline model."}) as srv:
        register_model(home, ws, srv.url)
        assert worker_daemon.start_worker(home)["ok"]
        try:
            svc = RillService(home=home)
            res = svc.start_task(TaskRequest(
                task="Say hello", workdir=ws, provider="offline", profile="neutral",
                kind="run", interaction_mode="chat", sandbox="local", max_total_cost=0,
                max_turns=2, enable_goal_tool=False, enable_team_tool=False, settlement_enabled=False,
            ))
            tid = res["task_id"]
            wait_for(lambda: task_status(home, tid) == "idle", timeout=40,
                     message=f"status={task_status(home, tid)}")
            assert not tid.startswith("camp-")
            assert worker_daemon.worker_status(home)["queue_length"] == 0
            assert worker_daemon.worker_is_online(home)
        finally:
            worker_daemon.stop_worker(home, timeout_s=10)
    assert srv.count >= 1


def test_worker_cli_status_and_logs(tmp_path: Path, monkeypatch, capsys) -> None:
    from rill.cli import main as cli_main

    monkeypatch.setenv("RILL_HOME", str(tmp_path / "home"))
    assert cli_main(["worker", "status", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["online"] is False
    assert cli_main(["worker", "config", "--set", "worker.max_concurrent_tasks=3"]) == 0
    cfg = json.loads(capsys.readouterr().out)
    assert cfg["worker"]["max_concurrent_tasks"] == 3
    assert cli_main(["worker", "logs"]) == 0
    assert "暂无" in capsys.readouterr().out


def test_worker_config_defaults_are_unlimited_and_validated(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    cfg = load_worker_config(home)
    assert cfg["budget"]["daily_limit_usd"] is None
    assert cfg["budget"]["monthly_limit_usd"] is None
    assert cfg["worker"]["max_concurrent_tasks"] == DEFAULT_WORKER_SETTINGS["worker"]["max_concurrent_tasks"]
    with pytest.raises(ValueError):
        save_worker_config(home, {**cfg, "budget": {**cfg["budget"], "timezone": "Not/AZone"}})
    with pytest.raises(ValueError):
        save_worker_config(home, {**cfg, "worker": {**cfg["worker"], "max_concurrent_tasks": 0}})
    (home / "worker.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError, match="无法读取"):
        load_worker_config(home)


@pytest.mark.skipif(os.name == "nt", reason="POSIX zombie semantics (os.kill(pid, 0) succeeds for zombies)")
def test_is_pid_alive_treats_zombie_process_as_dead() -> None:
    """CI portability: an exited-but-unreaped child must not be reported as alive."""
    pid = os.fork()
    if pid == 0:  # pragma: no cover - child branch
        os._exit(0)
    try:
        wait_for(lambda: not is_pid_alive(pid), timeout=10, message="zombie child reported alive")
    finally:
        os.waitpid(pid, 0)
