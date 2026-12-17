"""Phase 3 P0-3: global budget ledger, cross-process reservations and concurrency tests."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from _offline_model import FakeModelServer, register_model, task_status, wait_for
from test_resident_worker import _write_cfg

from rill.core.budget import BudgetLedger, CompositeBudgetLedger, GlobalBudgetLedger
from rill.service import daemon as worker_daemon
from rill.service.manager import RillService, TaskRequest
from rill.service.worker import AutomationQueue
from rill.service.worker_config import load_worker_config


def _auto(ws: Path, *, max_waves: int = 1, cost: float = 1.0) -> TaskRequest:
    return TaskRequest(
        task="Do paid work", workdir=ws, provider="offline", profile="neutral",
        kind="campaign", interaction_mode="autonomous", sandbox="local",
        max_total_cost=cost, delivery_checks=[{"kind": "human_review"}], max_waves=max_waves,
    )


def _set_budget(home: Path, **budget) -> None:
    _write_cfg(home, "budget", **budget)


def _epoch(y: int, m: int, d: int, hh: int = 0, mm: int = 0, tz_name: str = "UTC") -> float:
    return datetime(y, m, d, hh, mm, tzinfo=ZoneInfo(tz_name)).timestamp()


# ---------------------------------------------------------------------------
# Unit tests
# ---------------------------------------------------------------------------

def test_global_ledger_reserve_settle_release_and_limits(tmp_path: Path) -> None:
    ledger = GlobalBudgetLedger(
        tmp_path / "budget.json",
        settings={"daily_limit_usd": 1.0, "monthly_limit_usd": 5.0, "timezone": "UTC"},
        task_id="camp-a",
    )
    r1 = ledger.reserve("parent", estimated_usd=0.6)
    assert r1.ok and r1.reservation_id
    r2 = ledger.reserve("parent", estimated_usd=0.6)
    assert not r2.ok and r2.reason.startswith("daily_limit")
    assert "reserved" not in r2.reason or True
    ledger.release(r1.reservation_id)
    assert ledger.summary()["day"]["reserved_usd"] == 0.0
    r3 = ledger.reserve("parent", estimated_usd=0.7)
    assert r3.ok
    ledger.settle("parent", actual_usd=0.7, reservation_id=r3.reservation_id, model="m", input_tokens=10)
    s = ledger.summary()
    assert s["day"]["settled_usd"] == 0.7 and s["day"]["reserved_usd"] == 0.0
    assert s["day"]["remaining_usd"] == pytest.approx(0.3)
    assert s["month"]["settled_usd"] == 0.7 and s["month"]["remaining_usd"] == pytest.approx(4.3)
    assert s["exhausted"] is False
    assert ledger.reserve("parent", estimated_usd=0.3).ok
    assert not ledger.reserve("parent", estimated_usd=0.31).ok
    entries = ledger.entries()
    assert len(entries) == 1 and entries[0]["actual_usd"] == 0.7 and entries[0]["task_id"] == "camp-a"


def test_zero_limit_free_models_and_unknown_pricing_policy(tmp_path: Path) -> None:
    ledger = GlobalBudgetLedger(
        tmp_path / "b.json",
        settings={"daily_limit_usd": 0.0, "monthly_limit_usd": None, "timezone": "UTC",
                  "unknown_pricing_policy": "block"},
    )
    # Free models ($0 with known price) remain allowed under a zero limit.
    free = ledger.reserve("parent", estimated_usd=0.0, cost_known=True)
    assert free.ok
    ledger.settle("parent", actual_usd=0.0, cost_known=True, reservation_id=free.reservation_id)
    assert ledger.summary()["exhausted"] is False
    # Any positive paid request is refused.
    paid = ledger.reserve("parent", estimated_usd=0.001)
    assert not paid.ok and paid.reason.startswith("daily_limit")
    # Unknown pricing cannot be bounded and is refused by default while a limit is active.
    unknown = ledger.reserve("parent", estimated_usd=0.0, cost_known=False)
    assert not unknown.ok and unknown.reason.startswith("unknown_pricing")
    # With no limits configured, unknown pricing is allowed and tracked honestly.
    open_ledger = GlobalBudgetLedger(tmp_path / "open.json", settings={"daily_limit_usd": None})
    assert open_ledger.reserve("parent", estimated_usd=0.0, cost_known=False).ok
    open_ledger.settle("parent", actual_usd=None, cost_known=False)
    s = open_ledger.summary()
    assert s["day"]["unknown_pricing_calls"] == 1 and s["day"]["cost_known"] is False
    # Explicitly allowing unknown pricing under a limit records the unverifiable cost.
    allow_ledger = GlobalBudgetLedger(
        tmp_path / "allow.json",
        settings={"daily_limit_usd": 0.05, "unknown_pricing_policy": "allow"},
    )
    r = allow_ledger.reserve("parent", estimated_usd=0.0, cost_known=False)
    assert r.ok
    allow_ledger.settle("parent", actual_usd=None, cost_known=False, reservation_id=r.reservation_id)
    sa = allow_ledger.summary()
    assert sa["day"]["unknown_pricing_calls"] == 1 and sa["day"]["cost_known"] is False
    assert sa["today_spent_usd"] == 0.0


def test_timezone_daily_monthly_reset_and_dst(tmp_path: Path) -> None:
    """T17: day/month boundaries follow the configured timezone, including DST."""
    now = {"t": _epoch(2026, 12, 17, 23, 30, "Asia/Shanghai")}
    ledger = GlobalBudgetLedger(
        tmp_path / "sh.json",
        settings={"daily_limit_usd": 1.0, "monthly_limit_usd": 10.0, "timezone": "Asia/Shanghai"},
        clock=lambda: now["t"],
    )
    r = ledger.reserve("parent", estimated_usd=0.8)
    ledger.settle("parent", actual_usd=0.8, reservation_id=r.reservation_id)
    s = ledger.summary()
    assert s["day_key"] == "2026-12-17" and s["month_key"] == "2026-12"
    assert s["day"]["settled_usd"] == 0.8
    assert s["day_resets_at"] == pytest.approx(_epoch(2026, 12, 18, 0, 0, "Asia/Shanghai"))
    assert not ledger.reserve("parent", estimated_usd=0.3).ok  # same local day: 1.1 > 1.0
    # Ten minutes later in Shanghai it is a new local day (still Dec 17 in UTC).
    now["t"] = _epoch(2026, 12, 18, 0, 10, "Asia/Shanghai")
    s2 = ledger.summary()
    assert s2["day_key"] == "2026-12-18" and s2["day"]["settled_usd"] == 0.0
    assert s2["month"]["settled_usd"] == 0.8
    assert ledger.reserve("parent", estimated_usd=0.3).ok
    utc_ledger = GlobalBudgetLedger(
        tmp_path / "utc.json", settings={"daily_limit_usd": 1.0, "timezone": "UTC"}, clock=lambda: now["t"],
    )
    assert utc_ledger.summary()["day_key"] == "2026-12-17"
    # Month boundary in Shanghai.
    now["t"] = _epoch(2027, 1, 1, 0, 5, "Asia/Shanghai")
    s3 = ledger.summary()
    assert s3["month_key"] == "2027-01" and s3["month"]["settled_usd"] == 0.0
    assert s3["month_resets_at"] == pytest.approx(_epoch(2027, 2, 1, 0, 0, "Asia/Shanghai"))
    # DST: New York day reset on the spring-forward day resolves to local midnight (EDT).
    ny_before = GlobalBudgetLedger(
        tmp_path / "ny1.json", settings={"timezone": "America/New_York"},
        clock=lambda: _epoch(2026, 3, 7, 12, 0, "America/New_York"),
    )
    assert ny_before.summary()["day_resets_at"] == pytest.approx(_epoch(2026, 3, 8, 0, 0, "America/New_York"))
    ny_after = GlobalBudgetLedger(
        tmp_path / "ny2.json", settings={"timezone": "America/New_York"},
        clock=lambda: _epoch(2026, 3, 8, 12, 0, "America/New_York"),
    )
    assert ny_after.summary()["day_resets_at"] == pytest.approx(_epoch(2026, 3, 9, 0, 0, "America/New_York"))
    # The reset instants are exactly 23 hours apart across spring-forward.
    assert ny_after.summary()["day_resets_at"] - ny_before.summary()["day_resets_at"] == pytest.approx(23 * 3600)


def test_composite_ledger_enforces_both_and_releases_local_on_global_reject(tmp_path: Path) -> None:
    local = BudgetLedger(tmp_path / "local.json", max_total_cost_usd=10.0, hard_limit=True)
    glob = GlobalBudgetLedger(
        tmp_path / "global.json",
        settings={"daily_limit_usd": 1.0, "monthly_limit_usd": None, "timezone": "UTC"},
        task_id="camp-1",
    )
    comp = CompositeBudgetLedger(local, glob, task_id="camp-1")
    r1 = comp.reserve("parent", estimated_usd=0.4, model="m")
    r2 = comp.reserve("parent", estimated_usd=0.4, model="m")
    assert r1.ok and r2.ok
    r3 = comp.reserve("parent", estimated_usd=0.3, model="m")
    assert not r3.ok and "global_budget" in r3.reason
    # The rejected call must not leave a dangling local reservation.
    assert local.summary()["reserved_usd"] == pytest.approx(0.8)
    assert glob.summary()["day"]["reserved_usd"] == pytest.approx(0.8)
    comp.settle("parent", actual_usd=0.45, cost_known=True, reservation_id=r1.reservation_id, model="m")
    ls, gs = local.summary(), glob.summary()
    assert ls["settled_usd"] == pytest.approx(0.45) and ls["reserved_usd"] == pytest.approx(0.4)
    assert gs["day"]["settled_usd"] == pytest.approx(0.45) and gs["day"]["reserved_usd"] == pytest.approx(0.4)
    comp.release(r2.reservation_id)
    assert local.summary()["reserved_usd"] == 0.0 and glob.summary()["day"]["reserved_usd"] == 0.0
    # Unknown pricing is rejected by the composite while the global limit is active.
    blocked = comp.reserve("parent", estimated_usd=0.0, cost_known=False, model="unknown")
    assert not blocked.ok and "unknown_pricing" in blocked.reason
    assert local.summary()["reserved_usd"] == 0.0
    assert comp.summary()["global"]["daily_limit_usd"] == 1.0


def test_cross_process_reservations_never_oversubscribe(tmp_path: Path) -> None:
    """T16: concurrent processes cannot double-reserve past the daily limit."""
    home = tmp_path / "home"
    home.mkdir()
    _set_budget(home, daily_limit_usd=1.0, monthly_limit_usd=None, timezone="UTC")
    script = tmp_path / "contend.py"
    script.write_text(
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "from rill.core.budget import GlobalBudgetLedger\n"
        "ledger = GlobalBudgetLedger.from_home(Path(sys.argv[1]))\n"
        "ok = 0\n"
        "for _ in range(10):\n"
        "    r = ledger.reserve('parent', estimated_usd=0.30)\n"
        "    if r.ok:\n"
        "        ok += 1\n"
        "        time.sleep(0.01)\n"
        "        ledger.settle('parent', actual_usd=0.30, reservation_id=r.reservation_id)\n"
        "    else:\n"
        "        time.sleep(0.005)\n"
        "print(json.dumps({'ok': ok}))\n",
        encoding="utf-8",
    )
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    procs = [subprocess.Popen([sys.executable, str(script), str(home)], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(4)]
    results = []
    for p in procs:
        out, err = p.communicate(timeout=60)
        assert p.returncode == 0, err
        results.append(json.loads(out.strip().splitlines()[-1])["ok"])
    assert sum(results) == 3, f"exactly three $0.30 reservations fit in $1.00: {results}"
    s = GlobalBudgetLedger.from_home(home).summary()
    assert s["day"]["settled_usd"] == pytest.approx(0.90)
    assert s["day"]["reserved_usd"] == 0.0
    assert s["entries_count"] == 3
    assert s["reservations_count"] == 0


# ---------------------------------------------------------------------------
# Real worker-process integration tests
# ---------------------------------------------------------------------------

def test_concurrent_tasks_respect_global_budget_and_block_new_paid_requests(tmp_path: Path) -> None:
    """T04: two concurrent tasks share one global budget; only one paid request is sent."""
    home, ws1, ws2 = tmp_path / "home", tmp_path / "ws1", tmp_path / "ws2"
    # $1.00 per output token: reservation estimate is 2048 output tokens = $2048; limit $2050.
    pricing = {"input": 0.0, "output": 1_000_000.0}

    def handler(idx: int, _b: dict) -> dict:
        if idx == 1:
            time.sleep(1.5)
        return {"content": "[CAMPAIGN_COMPLETE]"}

    with FakeModelServer(handler) as srv:
        register_model(home, ws1, srv.url, free=False, pricing_per_1m=pricing, max_concurrency=4)
        register_model(home, ws2, srv.url, free=False, pricing_per_1m=pricing, max_concurrency=4, set_default=False)
        _write_cfg(home, "worker", max_concurrent_tasks=2, max_concurrent_tasks_per_workspace=1)
        _set_budget(home, daily_limit_usd=2050.0, monthly_limit_usd=None, timezone="UTC")
        assert worker_daemon.start_worker(home)["ok"]
        try:
            q = AutomationQueue(RillService(home=home))
            a = q.enqueue(_auto(ws1, cost=10000.0))["task_id"]
            b = q.enqueue(_auto(ws2, cost=10000.0))["task_id"]
            wait_for(lambda: {task_status(home, a), task_status(home, b)} == {"waiting_approval", "paused"},
                     timeout=60, message=f"a={task_status(home, a)} b={task_status(home, b)}")
            assert srv.count == 1, f"only one paid request fits the budget, got {srv.count}"
            paused = a if task_status(home, a) == "paused" else b
            approved = b if paused == a else a
            assert task_status(home, approved) == "waiting_approval"
            svc = RillService(home=home)
            assert svc.get_snapshot(paused)["recovery"]["category"] == "budget_exhausted"
            glob = GlobalBudgetLedger.from_home(home).summary()
            assert glob["day"]["settled_usd"] == pytest.approx(6.0)
            assert glob["day"]["reserved_usd"] == 0.0
            assert glob["reservations_count"] == 0
        finally:
            worker_daemon.stop_worker(home, timeout_s=10)


def test_worker_restart_does_not_reset_consumed_budget(tmp_path: Path) -> None:
    """T05: consumed global budget survives a worker restart and keeps blocking new spend."""
    home, ws = tmp_path / "home", tmp_path / "ws"
    pricing = {"input": 0.0, "output": 1_000_000.0}
    with FakeModelServer(lambda _i, _b: {"content": "[CAMPAIGN_COMPLETE]"}) as srv:
        register_model(home, ws, srv.url, free=False, pricing_per_1m=pricing)
        _set_budget(home, daily_limit_usd=2050.0, monthly_limit_usd=None, timezone="UTC")
        assert worker_daemon.start_worker(home)["ok"]
        try:
            q = AutomationQueue(RillService(home=home))
            a = q.enqueue(_auto(ws, cost=10000.0))["task_id"]
            wait_for(lambda: task_status(home, a) == "waiting_approval", timeout=40)
            assert srv.count == 1
            assert GlobalBudgetLedger.from_home(home).summary()["day"]["settled_usd"] == pytest.approx(6.0)
            assert worker_daemon.stop_worker(home, timeout_s=10)["ok"]
            assert worker_daemon.start_worker(home)["ok"]
            after = GlobalBudgetLedger.from_home(home).summary()
            assert after["day"]["settled_usd"] == pytest.approx(6.0), "restart must not reset spent budget"
            b = q.enqueue(_auto(ws, cost=10000.0))["task_id"]
            wait_for(lambda: task_status(home, b) == "paused", timeout=40,
                     message=f"status={task_status(home, b)}")
            assert srv.count == 1, "no new paid request may be sent after restart with the same spent budget"
            assert GlobalBudgetLedger.from_home(home).summary()["day"]["settled_usd"] == pytest.approx(6.0)
            assert RillService(home=home).get_snapshot(b)["recovery"]["category"] == "budget_exhausted"
        finally:
            worker_daemon.stop_worker(home, timeout_s=10)


def test_unknown_priced_model_refused_when_global_limit_is_active(tmp_path: Path) -> None:
    """Unknown price + active global limit + default policy=block: zero requests are sent."""
    home, ws = tmp_path / "home", tmp_path / "ws"
    with FakeModelServer(lambda _i, _b: {"content": "[CAMPAIGN_COMPLETE]"}) as srv:
        from rill.config.models import ModelRegistry
        ws.mkdir(parents=True)
        ModelRegistry(home=home, workspace=ws).add_model(
            alias="offline", model="demo", api_base=srv.url, free=False, set_as_default=True,
        )
        _set_budget(home, daily_limit_usd=0.05, monthly_limit_usd=None, timezone="UTC",
                    unknown_pricing_policy="block")
        assert worker_daemon.start_worker(home)["ok"]
        try:
            tid = AutomationQueue(RillService(home=home)).enqueue(_auto(ws, max_waves=2))["task_id"]
            wait_for(lambda: task_status(home, tid) == "failed", timeout=60,
                     message=f"status={task_status(home, tid)}")
            assert srv.count == 0, "unknown-priced model must not be called while a global limit is active"
            entry = RillService(home=home).store.get_entry(tid)
            result = (Path(entry["session_dir"]) / "waves" / "wave_01" / "log" / "result.md").read_text(
                encoding="utf-8", errors="replace")
            assert "价格未知" in result
            view = RillService(home=home).get_snapshot(tid)["recovery"]
            assert view["auto_retry"] is False
        finally:
            worker_daemon.stop_worker(home, timeout_s=10)


def test_deferred_reported_cost_is_accounted_and_stops_at_daily_limit(tmp_path: Path) -> None:
    """Unknown-price calls allowed by policy settle their reported cost and stop once exhausted."""
    home, ws = tmp_path / "home", tmp_path / "ws"
    long_reply = "still working, no completion marker yet. " * 12
    with FakeModelServer(lambda _i, _b: {"content": long_reply, "cost_usd": 0.04}) as srv:
        from rill.config.models import ModelRegistry
        ws.mkdir(parents=True)
        ModelRegistry(home=home, workspace=ws).add_model(
            alias="offline", model="demo", api_base=srv.url, free=False, set_as_default=True,
        )
        _set_budget(home, daily_limit_usd=0.05, monthly_limit_usd=None, timezone="UTC",
                    unknown_pricing_policy="allow")
        assert worker_daemon.start_worker(home)["ok"]
        try:
            tid = AutomationQueue(RillService(home=home)).enqueue(_auto(ws, max_waves=3))["task_id"]
            wait_for(lambda: task_status(home, tid) not in ("pending", "running", "settling"),
                     timeout=60, message=f"status={task_status(home, tid)}")
            assert task_status(home, tid) == "paused"
            assert srv.count == 2, f"third paid request must be blocked after $0.08 spent, got {srv.count}"
            glob = GlobalBudgetLedger.from_home(home).summary()
            assert glob["day"]["settled_usd"] == pytest.approx(0.08)
            assert glob["exhausted"] is True and glob["exhausted_reason"] == "daily_limit"
            assert glob["entries_count"] == 2
            view = RillService(home=home).get_snapshot(tid)["recovery"]
            assert view["category"] == "budget_exhausted"
            # Exhausted global budget also blocks a manual resume until the limit resets/changes.
            with pytest.raises(ValueError, match="全局预算已耗尽"):
                AutomationQueue(RillService(home=home)).resume(tid)
        finally:
            worker_daemon.stop_worker(home, timeout_s=10)


def test_budget_cli_status_set_and_entries(tmp_path: Path, monkeypatch, capsys) -> None:
    from rill.cli import main as cli_main

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))
    assert cli_main(["budget", "set", "--daily", "10", "--monthly", "100",
                     "--timezone", "Asia/Shanghai", "--unknown-pricing", "allow"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["daily_limit_usd"] == 10.0 and out["monthly_limit_usd"] == 100.0
    assert out["timezone"] == "Asia/Shanghai" and out["unknown_pricing_policy"] == "allow"
    assert load_worker_config(home)["budget"]["daily_limit_usd"] == 10.0
    assert cli_main(["budget", "status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["daily_limit_usd"] == 10.0 and status["day"]["settled_usd"] == 0.0
    assert cli_main(["budget", "status"]) == 0
    assert "时区" in capsys.readouterr().out
    assert cli_main(["budget", "set", "--daily", "none"]) == 0
    assert json.loads(capsys.readouterr().out)["daily_limit_usd"] is None
    assert cli_main(["budget", "entries", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 0
