"""Regression tests across the daemon, retry queue, budget and schedule boundaries."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from rill.core.budget import GlobalBudgetLedger
from rill.service import recovery
from rill.service.daemon import WorkerDaemon
from rill.service.scheduler import Scheduler
from test_schedules_and_autostart import _env, _sched_data


def test_global_reservation_settled_once_across_processes(tmp_path):
    ledger = GlobalBudgetLedger.from_home(tmp_path)
    rid = ledger.reserve("parent", estimated_usd=0.5).reservation_id
    program = ("from pathlib import Path;import sys;from rill.core.budget import GlobalBudgetLedger;"
               "GlobalBudgetLedger.from_home(Path(sys.argv[1])).settle("
               "'parent',actual_usd=0.3,reservation_id=sys.argv[2])")
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    procs = [subprocess.Popen([sys.executable, "-c", program, str(tmp_path), rid], env=env) for _ in range(2)]
    assert [p.wait(timeout=30) for p in procs] == [0, 0]
    assert ledger.summary()["day"]["settled_usd"] == 0.3
    assert len(ledger.entries()) == 1


def test_corrupt_global_ledger_cannot_reset_spending(tmp_path):
    ledger = GlobalBudgetLedger(tmp_path / "ledger.json", settings={"daily_limit_usd": 1})
    ledger.settle("parent", actual_usd=1)
    ledger.path.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError):
        ledger.reserve("parent", estimated_usd=1)
    assert ledger.path.read_text(encoding="utf-8") == "{"


def _queued(tmp_path):
    home, ws, _, queue, store, scheduler, _ = _env(tmp_path)
    sid = store.create(_sched_data(ws, kind="interval", every_s=60))["schedule_id"]
    tid = scheduler.manual_run(sid)["task_id"]
    return home, queue._state(tid), tid


def test_startup_honors_disabled_recovery(tmp_path):
    home, lc, tid = _queued(tmp_path)
    daemon = WorkerDaemon(home)
    daemon.config["worker"]["auto_recover"] = False
    os.utime(daemon.queue._path(tid), (time.time()-60,) * 2)
    daemon._startup_recovery(time.time())
    assert lc.load().status == "paused"


def test_retry_count_survives_actual_requeue(tmp_path):
    home, lc, tid = _queued(tmp_path)
    daemon = WorkerDaemon(home)
    daemon.queue.worker_online = lambda: True
    daemon.config["worker"]["max_retries"] = 1
    for _ in range(2):
        lc.transition("failed", expected="pending", reason="HTTP 503 service unavailable",
                      summary_update={"raw_status": "error", "stop_reason": "provider_unavailable"})
        daemon._after_exit(tid, 1)
        daemon._run_due_retries(time.time() + 1000)
    assert lc.load().status == "failed"
    assert recovery.load_retry_state(lc.path)["attempts"] == 1


def test_restart_keeps_retry_deadline(tmp_path):
    home, lc, tid = _queued(tmp_path)
    daemon = WorkerDaemon(home)
    lc.transition("failed", expected="pending", reason="HTTP 503 service unavailable",
                  summary_update={"raw_status": "error", "stop_reason": "provider_unavailable"})
    daemon._after_exit(tid, 1)
    due = daemon._retry_after[tid]
    restarted = WorkerDaemon(home)
    restarted.queue.worker_online = lambda: True
    restarted._startup_recovery(time.time())
    restarted._run_due_retries(due-1)
    assert lc.load().status == "failed"
    restarted._run_due_retries(due+1)
    assert lc.load().status == "pending"


def test_manual_run_respects_unfinished_instance(tmp_path):
    _, ws, _, _, store, scheduler, launches = _env(tmp_path)
    sid = store.create(_sched_data(ws, kind="interval", every_s=60))["schedule_id"]
    scheduler.manual_run(sid)
    with pytest.raises(ValueError):
        scheduler.manual_run(sid)
    assert len(launches) == 1


def test_history_trimming_preserves_spending_and_open_jobs(tmp_path):
    home, ws, _, queue, store, scheduler, _ = _env(tmp_path)
    sid = store.create(_sched_data(ws, kind="interval", every_s=60, total_budget_usd=3))["schedule_id"]
    tid = scheduler.manual_run(sid)["task_id"]
    rows = [{"status": "completed", "cost_usd": 2.5}, *store.load_runs(sid)]
    store.save_runs(sid, rows + [{"status": "missed"}] * 200)
    view = Scheduler(home).details(sid)
    assert view["spent_usd"] == 2.5
    assert view["unfinished_runs"] == 1
    assert queue._state(tid).load().status == "pending"

@pytest.mark.parametrize("periods", [12, 720])
def test_run_once_uses_latest_due_slot(tmp_path, periods):
    _, ws, _, _, store, scheduler, _ = _env(tmp_path)
    t0 = 1700000000
    sid = store.create(_sched_data(ws, kind="interval", every_s=60, misfire_policy="run_once"),
                       now=t0)["schedule_id"]
    store.mutate(sid, lambda s: {**s, "anchor_at": t0})
    now = t0 + periods * 60
    runs = scheduler.tick(now)
    assert [r["scheduled_for"] for r in runs] == [now]
    assert not scheduler.tick(now)

def test_cron_backlog_returns_latest_slot_only(tmp_path):
    _, ws, _, _, store, scheduler, _ = _env(tmp_path)
    t0 = 1700000040
    rule = _sched_data(ws, kind="cron", cron="* * * * *", misfire_policy="run_once")
    store.create(rule, now=t0)
    when = t0 + 60 * 900
    assert [r["scheduled_for"] for r in scheduler.tick(when)] == [when]
    assert not scheduler.tick(when)


def test_manual_run_concurrent_with_manual_run(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    home, ws, _, _, store, scheduler, _ = _env(tmp_path)
    sid = store.create(_sched_data(ws, kind="interval", every_s=60))["schedule_id"]
    barrier = Barrier(2)

    def launch(_):
        instance = Scheduler(home, defer_launch=True)
        barrier.wait(timeout=10)
        try:
            return instance.manual_run(sid)["task_id"]
        except ValueError as exc:
            assert "尚未完成" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(bool(tid) for tid in pool.map(launch, [0, 1])) == 1
    assert scheduler.details(sid)["unfinished_runs"] == 1

def test_recover_cannot_bypass_resident_worker(tmp_path):
    home, lc, tid = _queued(tmp_path)
    daemon = WorkerDaemon(home)
    daemon.queue.worker_online = lambda: True
    launches = []
    daemon.queue._launch = lambda job: launches.append(job)
    assert daemon.queue.recover() == []
    assert not launches and lc.load().status == "pending"

def test_workbench_respects_disabled_auto_recovery(tmp_path):
    from rill.service.worker_config import load_worker_config, save_worker_config

    home, lc, tid = _queued(tmp_path)
    cfg = load_worker_config(home)
    cfg["worker"]["auto_recover"] = False
    save_worker_config(home, cfg)
    daemon = WorkerDaemon(home)
    launches = []
    daemon.queue._launch = lambda job: launches.append(job) or {"task_id": job}
    assert daemon.queue.recover(automatic=True) == []
    assert not launches and lc.load().status == "pending"
    assert daemon.queue.recover() == [tid]
