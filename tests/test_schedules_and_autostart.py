"""Phase 3 P1-1/P1-2: scheduled tasks (cron/DST/misfire/overlap/budget) and opt-in autostart."""
from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from _offline_model import FakeModelServer, register_model, task_status, wait_for
from test_resident_worker import _spawn_secondary, _write_cfg

from rill.config.models import ModelRegistry
from rill.core.lifecycle import TaskLifecycleStore
from rill.service import autostart
from rill.service import daemon as worker_daemon
from rill.service.manager import RillService
from rill.service.scheduler import (
    ScheduleStore, Scheduler, cron_next, next_occurrence, normalize_schedule, parse_duration,
)
from rill.service.worker import AutomationQueue


def _ep(y: int, m: int, d: int, hh: int = 0, mm: int = 0, tz: str = "UTC") -> float:
    return datetime(y, m, d, hh, mm, tzinfo=ZoneInfo(tz)).timestamp()


def _sched_data(ws: Path, **over) -> dict:
    data = {
        "task": "Scheduled report", "workdir": str(ws), "per_run_cost_usd": 0.0,
        "timezone": "UTC", "profile": "neutral", "sandbox": "local", "provider": "offline",
        "delivery_checks": [{"kind": "human_review"}], "max_waves": 1,
    }
    data.update(over)
    return data


def _env(tmp_path: Path):
    home, ws = tmp_path / "home", tmp_path / "ws"
    register_model(home, ws, "http://127.0.0.1:9/v1")
    svc = RillService(home=home)
    queue = AutomationQueue(svc)
    launches: list[str] = []
    queue._launch = lambda tid: launches.append(tid) or {"task_id": tid, "status": "pending"}  # type: ignore[method-assign]
    store = ScheduleStore(home)
    sched = Scheduler(home, service=svc, queue=queue, store=store)
    return home, ws, svc, queue, store, sched, launches


def _set_times(store: ScheduleStore, sid: str, **fields) -> dict:
    return store.mutate(sid, lambda s: {**s, **fields})


# ---------------------------------------------------------------------------
# Time computation units
# ---------------------------------------------------------------------------

def test_cron_next_timezone_weekday_and_errors() -> None:
    utc = ZoneInfo("UTC")
    sh = ZoneInfo("Asia/Shanghai")
    assert cron_next("*/15 * * * *", _ep(2026, 12, 17, 10, 7), utc) == _ep(2026, 12, 17, 10, 15)
    assert cron_next("0 3 * * *", _ep(2026, 12, 17, 4, 0), utc) == _ep(2026, 12, 18, 3, 0)
    # 2026-12-17 is a Thursday; 1-5 includes Friday 18th 09:00.
    assert cron_next("0 9 * * 1-5", _ep(2026, 12, 17, 10, 0), utc) == _ep(2026, 12, 18, 9, 0)
    # 0 and 7 both mean Sunday.
    assert cron_next("0 0 * * 7", _ep(2026, 12, 17, 12, 0), utc) == _ep(2026, 12, 20, 0, 0)
    assert cron_next("0 0 * * 0", _ep(2026, 12, 17, 12, 0), utc) == _ep(2026, 12, 20, 0, 0)
    # Day-of-month OR day-of-week when both restricted: Friday 18th comes before the 20th (dom=20).
    nxt = cron_next("0 0 20 * 5", _ep(2026, 12, 17, 12, 0), utc)
    assert nxt == _ep(2026, 12, 18, 0, 0)
    # Explicit timezone: 09:00 Shanghai == 01:00 UTC.
    assert cron_next("0 9 * * *", _ep(2026, 12, 17, 0, 0), sh) == _ep(2026, 12, 17, 1, 0)
    assert cron_next("30 9 * * *", _ep(2026, 12, 17, 9, 30), sh) == _ep(2026, 12, 18, 1, 30)
    for bad in ("* * * *", "60 * * * *", "a * * * *", "*/0 * * * *", "* * 32 * *", "* * * 13 *", "* * * * 8"):
        with pytest.raises(ValueError):
            cron_next(bad, _ep(2026, 12, 17), utc)


def test_next_occurrence_all_kinds_including_dst_gap() -> None:
    assert next_occurrence({"kind": "once", "at": 1000.0, "timezone": "UTC"}, 900.0) == 1000.0
    assert next_occurrence({"kind": "once", "at": 1000.0, "timezone": "UTC"}, 1000.0) is None
    interval = {"kind": "interval", "every_s": 60, "anchor_at": 1000.0, "timezone": "UTC"}
    assert next_occurrence(interval, 900.0) == 1000.0
    assert next_occurrence(interval, 1000.0) == 1060.0
    assert next_occurrence(interval, 1030.0) == 1060.0
    assert next_occurrence(interval, 1060.0) == 1120.0
    daily = {"kind": "daily", "time": "09:30", "timezone": "Asia/Shanghai"}
    assert next_occurrence(daily, _ep(2026, 12, 17, 0, 0)) == _ep(2026, 12, 17, 1, 30)
    weekly = {"kind": "weekly", "time": "08:00", "weekdays": [0], "timezone": "UTC"}
    # Thursday -> next Monday 2026-12-21 08:00 UTC (weekday 0 = Monday).
    assert datetime.fromtimestamp(next_occurrence(weekly, _ep(2026, 12, 17, 12, 0)), ZoneInfo("UTC")).weekday() == 0
    assert next_occurrence(weekly, _ep(2026, 12, 17, 12, 0)) == _ep(2026, 12, 21, 8, 0)
    # DST gap: 02:30 does not exist on 2026-03-08 in New York -> shifted to 03:00 EDT (07:00 UTC).
    dst_daily = {"kind": "daily", "time": "02:30", "timezone": "America/New_York"}
    got = next_occurrence(dst_daily, _ep(2026, 3, 8, 0, 0, "America/New_York"))
    assert got == _ep(2026, 3, 8, 3, 0, "America/New_York")
    assert datetime.fromtimestamp(got, ZoneInfo("America/New_York")).strftime("%H:%M") == "03:00"


def test_duration_parsing_and_validation() -> None:
    assert parse_duration("30s") == 30 and parse_duration("5m") == 300 and parse_duration("2h") == 7200
    assert parse_duration(45) == 45
    for bad in ("0s", "-5s", "abc", ""):
        with pytest.raises(ValueError):
            parse_duration(bad)


# ---------------------------------------------------------------------------
# Store semantics
# ---------------------------------------------------------------------------

def test_schedule_store_create_update_toggle_remove_and_validation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    _write_cfg(home, "budget", timezone="Asia/Shanghai")
    store = ScheduleStore(home)
    data = _sched_data(ws, at=_ep(2026, 12, 20, 9, 0, "Asia/Shanghai"))
    data.pop("timezone")
    sched = store.create(data, now=1000.0)
    assert sched["timezone"] == "Asia/Shanghai"  # inherited from budget.timezone when omitted
    assert sched["kind"] == "once" and sched["enabled"] is True
    assert [s["schedule_id"] for s in store.list_schedules()] == [sched["schedule_id"]]
    updated = store.update(sched["schedule_id"], {"title": "Renamed", "per_run_cost_usd": 1.25}, now=2000.0)
    assert updated["title"] == "Renamed" and updated["per_run_cost_usd"] == 1.25
    assert updated["created_at"] == sched["created_at"] and updated["last_checked_at"] == 2000.0
    disabled = store.set_enabled(sched["schedule_id"], False, now=2100.0)
    assert disabled["enabled"] is False
    enabled = store.set_enabled(sched["schedule_id"], True, now=2200.0)
    assert enabled["enabled"] is True and enabled["last_checked_at"] == 2200.0
    assert store.delete(sched["schedule_id"]) is True
    assert store.delete(sched["schedule_id"]) is False
    with pytest.raises(KeyError):
        store.get(sched["schedule_id"])

    bad_cases = [
        {**_sched_data(ws, at=1.0), "per_run_cost_usd": None},
        _sched_data(ws, kind="weekly", time="09:00"),  # missing weekdays
        _sched_data(ws, kind="daily"),  # missing time
        _sched_data(ws, kind="cron", cron="not a cron"),
        _sched_data(ws, kind="Daily", time="09:00"),
        _sched_data(ws, kind="daily", time="25:00"),
        _sched_data(ws, at=1.0, timezone="Mars/Olympus"),
        _sched_data(ws, kind="interval", every_s=0),
        _sched_data(ws, at=1.0, overlap_policy="allow"),
        _sched_data(ws, at=1.0, misfire_policy="always"),
        _sched_data(ws, at=1.0, acceptance="weird"),
        {**_sched_data(ws, at=1.0), "unknown_field": 1},
    ]
    for bad in bad_cases:
        with pytest.raises(ValueError):
            normalize_schedule(bad, home=home)


# ---------------------------------------------------------------------------
# Scheduler behaviour (deterministic clock, patched launch)
# ---------------------------------------------------------------------------

def test_due_once_fires_exactly_once_with_relation(tmp_path: Path) -> None:
    home, ws, svc, queue, store, sched, launches = _env(tmp_path)
    t0 = _ep(2026, 6, 1, 12, 0)
    sid = store.create(_sched_data(ws, at=t0 - 5, title="One shot"))["schedule_id"]
    _set_times(store, sid, created_at=t0 - 10, last_checked_at=t0 - 10)
    created = sched.tick(t0)
    assert len(created) == 1 and launches == [created[0]["task_id"]]
    tid = created[0]["task_id"]
    entry = svc.store.get_entry(tid)
    rec = TaskLifecycleStore(Path(entry["state_path"])).load()
    assert rec.status == "pending" and rec.summary["schedule_id"] == sid
    assert rec.summary["schedule_run_id"] == created[0]["run_id"]
    assert rec.summary["scheduled_for"] == pytest.approx(t0 - 5)
    job = json.loads((home / "tasks" / "jobs" / f"{tid}.json").read_text(encoding="utf-8"))
    assert job["max_total_cost"] == 0.0
    # Tick again: the fired slot is never re-triggered.
    assert sched.tick(t0 + 1) == []
    assert len(store.load_runs(sid)) == 1 and len(launches) == 1
    detail = sched.details(sid, now=t0 + 2)
    assert detail["next_run_at"] is None and len(detail["runs"]) == 1
    assert detail["runs"][0]["task_id"] == tid


def test_missed_occurrences_default_skip_with_optional_run_once(tmp_path: Path) -> None:
    """T10: occurrences missed while the machine was off are skipped (or only the latest is run)."""
    home, ws, svc, queue, store, sched, launches = _env(tmp_path)
    now = _ep(2026, 12, 17, 12, 0)
    start = _ep(2026, 12, 14, 10, 0)
    # Daily 09:00 UTC; three occurrences were missed (15th, 16th, 17th).
    sid = store.create(_sched_data(ws, kind="daily", time="09:00"))["schedule_id"]
    _set_times(store, sid, created_at=start, last_checked_at=start)
    assert sched.tick(now) == []
    runs = store.load_runs(sid)
    missed = [r for r in runs if r["status"] == "missed"]
    assert len(missed) == 3 and all(r["task_id"] is None for r in missed)
    assert [r["scheduled_for"] for r in missed] == [_ep(2026, 12, 15, 9), _ep(2026, 12, 16, 9), _ep(2026, 12, 17, 9)]
    assert launches == []
    detail = sched.details(sid, now=now)
    assert detail["next_run_at"] == _ep(2026, 12, 18, 9)
    assert detail["last_checked_at"] == now
    # run_once: only the latest missed occurrence is executed.
    sid2 = store.create(_sched_data(ws, kind="daily", time="09:00", misfire_policy="run_once"))["schedule_id"]
    _set_times(store, sid2, created_at=start, last_checked_at=start)
    created = sched.tick(now)
    assert len(created) == 1 and len(launches) == 1
    runs2 = store.load_runs(sid2)
    assert [r["status"] for r in runs2] == ["missed", "missed", "pending"]
    assert runs2[-1]["scheduled_for"] == pytest.approx(_ep(2026, 12, 17, 9))
    # Within the grace window (300s), a due slot fires normally.
    sid3 = store.create(_sched_data(ws, kind="daily", time="11:58"))["schedule_id"]
    _set_times(store, sid3, created_at=now - 3600, last_checked_at=now - 3600)
    created3 = sched.tick(now)
    assert len(created3) == 1 and created3[0]["scheduled_for"] == pytest.approx(now - 120)


def test_overlap_is_skipped_until_previous_instance_finishes(tmp_path: Path) -> None:
    home, ws, svc, queue, store, sched, launches = _env(tmp_path)
    t0 = _ep(2026, 6, 1, 0, 0)
    sid = store.create(_sched_data(ws, kind="interval", every_s=60))["schedule_id"]
    _set_times(store, sid, created_at=t0 - 61, last_checked_at=t0 - 61, anchor_at=t0 - 60)
    first = sched.tick(t0)
    assert len(first) == 1
    tid1 = first[0]["task_id"]
    t1 = t0 + 60
    assert sched.tick(t1) == []
    runs = store.load_runs(sid)
    assert runs[-1]["status"] == "skipped_overlap" and runs[-1]["task_id"] is None
    assert len(launches) == 1
    # Finish the first instance -> the next slot fires again.
    entry = svc.store.get_entry(tid1)
    lc = TaskLifecycleStore(Path(entry["state_path"]))
    lc.transition("running")
    lc.transition("settling")
    rec, _ = lc.transition("completed")
    svc.store.sync_record(rec)
    second = sched.tick(t0 + 120)
    assert len(second) == 1 and second[0]["task_id"] != tid1
    assert len(launches) == 2
    # Details reflect the linked task statuses.
    detail = sched.details(sid, now=t0 + 121)
    statuses = {r["task_id"]: r["status"] for r in detail["runs"] if r["task_id"]}
    assert statuses[tid1] == "completed" and statuses[second[0]["task_id"]] == "pending"


def test_cumulative_budget_is_distinct_from_per_run_budget(tmp_path: Path) -> None:
    home, ws, svc, queue, store, sched, launches = _env(tmp_path)
    t0 = _ep(2026, 6, 1, 0, 0)
    sid = store.create(_sched_data(ws, kind="interval", every_s=60, per_run_cost_usd=1.0, total_budget_usd=2.5))["schedule_id"]
    _set_times(store, sid, created_at=t0 - 61, last_checked_at=t0 - 61, anchor_at=t0 - 60)
    first = sched.tick(t0)
    assert len(first) == 1
    tid1 = first[0]["task_id"]
    job = json.loads((home / "tasks" / "jobs" / f"{tid1}.json").read_text(encoding="utf-8"))
    assert job["max_total_cost"] == 1.0  # per-run budget, never the cumulative total
    # Finish instance 1 with $2.00 consumed; the next run ($1.00) would exceed the $2.50 total.
    entry = svc.store.get_entry(tid1)
    lc = TaskLifecycleStore(Path(entry["state_path"]))
    lc.transition("running")
    rec, _ = lc.transition("completed", summary_update={"cost_usd": 2.0, "cost_known": True})
    svc.store.sync_record(rec)
    assert sched.tick(t0 + 60) == []
    runs = store.load_runs(sid)
    assert runs[-1]["status"] == "skipped_budget" and "累计预算不足" in runs[-1]["reason"]
    assert len(launches) == 1
    with pytest.raises(ValueError, match="累计预算不足"):
        sched.manual_run(sid, now=t0 + 61)
    detail = sched.details(sid, now=t0 + 61)
    assert detail["spent_usd"] == pytest.approx(2.0) and detail["remaining_budget_usd"] == pytest.approx(0.5)
    # --force still allows an explicit manual execution.
    forced = sched.manual_run(sid, force=True, now=t0 + 62)
    assert forced["status"] == "pending" and forced["trigger"] == "manual"
    assert len(launches) == 2


def test_editing_schedule_does_not_change_created_instances(tmp_path: Path) -> None:
    home, ws, svc, queue, store, sched, launches = _env(tmp_path)
    t0 = _ep(2026, 6, 1, 0, 0)
    sid = store.create(_sched_data(ws, kind="interval", every_s=60, per_run_cost_usd=0.5))["schedule_id"]
    _set_times(store, sid, created_at=t0 - 61, last_checked_at=t0 - 61, anchor_at=t0 - 60)
    first = sched.tick(t0)
    tid1 = first[0]["task_id"]
    store.update(sid, {"task": "NEW TASK after edit", "per_run_cost_usd": 2.0}, now=t0 + 1)
    job1 = json.loads((home / "tasks" / "jobs" / f"{tid1}.json").read_text(encoding="utf-8"))
    assert job1["task"] == "Scheduled report" and job1["max_total_cost"] == 0.5
    entry = svc.store.get_entry(tid1)
    lc = TaskLifecycleStore(Path(entry["state_path"]))
    lc.transition("running")
    rec, _ = lc.transition("completed", summary_update={"cost_usd": 0.1, "cost_known": True})
    svc.store.sync_record(rec)
    second = sched.tick(t0 + 60)
    assert len(second) == 1
    job2 = json.loads((home / "tasks" / "jobs" / f"{second[0]['task_id']}.json").read_text(encoding="utf-8"))
    assert job2["task"] == "NEW TASK after edit" and job2["max_total_cost"] == 2.0
    entry1 = svc.store.get_entry(tid1)
    rec1 = TaskLifecycleStore(Path(entry1["state_path"])).load()
    assert rec1.summary["schedule_id"] == sid and rec1.objective == "Scheduled report"


# ---------------------------------------------------------------------------
# Real worker processes
# ---------------------------------------------------------------------------

def test_resident_worker_fires_due_schedule(tmp_path: Path) -> None:
    home, ws = tmp_path / "home", tmp_path / "ws"
    with FakeModelServer(lambda _i, _b: {"content": "[CAMPAIGN_COMPLETE]"}) as srv:
        register_model(home, ws, srv.url)
        sid = ScheduleStore(home).create(_sched_data(ws, at=time.time() - 1, title="Worker fires me"))["schedule_id"]
        assert worker_daemon.start_worker(home)["ok"]
        try:
            def _task():
                runs = ScheduleStore(home).load_runs(sid)
                return runs[0].get("task_id") if runs and runs[0].get("task_id") else None

            tid = wait_for(_task, timeout=30, message="schedule did not create an instance")
            wait_for(lambda: task_status(home, tid) == "waiting_approval", timeout=40,
                     message=f"status={task_status(home, tid)}")
            assert srv.count == 1
            detail = Scheduler(home, store=ScheduleStore(home)).details(sid)
            assert detail["runs"][0]["task_id"] == tid
            task_rec = RillService(home=home).store.get_record(tid)
            assert task_rec.summary["schedule_id"] == sid
            assert task_rec.summary["schedule_trigger"] == "scheduled"
            assert detail["spent_usd"] == pytest.approx(0.0)
        finally:
            worker_daemon.stop_worker(home, timeout_s=10)


def test_concurrent_schedulers_never_duplicate_a_slot(tmp_path: Path) -> None:
    """T09: two live workers both see the due slot; exactly one instance is created."""
    home, ws = tmp_path / "home", tmp_path / "ws"
    with FakeModelServer(lambda _i, _b: {"content": "[CAMPAIGN_COMPLETE]", "sleep": 0.5}) as srv:
        register_model(home, ws, srv.url)
        sid = ScheduleStore(home).create(_sched_data(ws, at=time.time() - 1, title="Race slot"))["schedule_id"]
        procs = [_spawn_secondary(home), _spawn_secondary(home)]
        try:
            def _task():
                runs = ScheduleStore(home).load_runs(sid)
                return runs[0].get("task_id") if runs and runs[0].get("task_id") else None

            tid = wait_for(_task, timeout=30, message="schedule did not fire")
            wait_for(lambda: task_status(home, tid) == "waiting_approval", timeout=40,
                     message=f"status={task_status(home, tid)}")
            time.sleep(1.0)  # let the other scheduler tick again
            runs = ScheduleStore(home).load_runs(sid)
            assert len(runs) == 1, f"exactly one instance for the slot, got {runs}"
            campaigns = [t for t in RillService(home=home).store.list_tasks(limit=50) if t["kind"] == "campaign"]
            assert len(campaigns) == 1
        finally:
            worker_daemon.request_worker_stop(home)
            for p in procs:
                try:
                    p.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    p.kill()
    assert srv.count == 1


# ---------------------------------------------------------------------------
# Autostart registration (isolated, no real OS registration)
# ---------------------------------------------------------------------------

class _FakeRunner:
    def __init__(self, rc: int = 0, stdout: str = ""):
        self.calls: list[list[str]] = []
        self.rc = rc
        self.stdout = stdout

    def __call__(self, args, **_kw):
        self.calls.append(list(args))
        return subprocess.CompletedProcess(args, returncode=self.rc, stdout=self.stdout, stderr="")


def test_autostart_plans_for_every_platform_never_embed_secrets(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-super-secret-do-not-leak")
    monkeypatch.setenv("RILL_UI_TOKEN", "ui-secret-do-not-leak")
    home = tmp_path / "Rill 配置 目录" / "home"
    home.mkdir(parents=True)

    win = autostart.autostart_plan(home, system="Windows")
    assert win["supported"] and win["method"].startswith("Task Scheduler")
    launcher = win["files"][win["target"]]
    assert str(home.resolve()) in launcher and str(Path(sys.executable)) in launcher
    assert "-m rill.service.daemon" in launcher
    assert "sk-super-secret" not in launcher and "ui-secret" not in launcher
    create_cmd = win["enable_commands"][0]
    assert create_cmd[:3] == ["schtasks", "/Create", "/TN"] and "ONLOGON" in create_cmd and "LIMITED" in create_cmd
    assert win["target"].endswith("autostart_launcher.cmd")

    mac = autostart.autostart_plan(home, system="Darwin")
    plist = plistlib.loads(mac["files"][mac["target"]])
    assert plist["Label"] == autostart.LAUNCH_LABEL
    assert plist["ProgramArguments"] == [sys.executable, "-m", "rill.service.daemon"]
    assert plist["EnvironmentVariables"]["RILL_HOME"] == str(home.resolve())
    assert plist["RunAtLoad"] is True and plist["KeepAlive"] is False
    dumped = mac["files"][mac["target"]].decode("utf-8")
    assert "sk-super-secret" not in dumped and "ui-secret" not in dumped
    assert mac["enable_commands"][0][:3] == ["launchctl", "load", "-w"]

    linux = autostart.autostart_plan(home, system="Linux")
    unit = linux["files"][linux["target"]]
    assert "[Service]" in unit and "WantedBy=default.target" in unit
    assert "RILL_HOME=" in unit and str(home.resolve()) in unit and "-m rill.service.daemon" in unit
    assert "sk-super-secret" not in unit and "ui-secret" not in unit
    assert linux["enable_commands"][-1] == ["systemctl", "--user", "enable", "--now", "rill-worker.service"]
    assert autostart.admin_required("Windows") is False
    assert autostart.admin_required("Darwin") is False and autostart.admin_required("Linux") is False
    unsupported = autostart.autostart_plan(home, system="Plan9")
    assert unsupported["supported"] is False


def test_autostart_enable_disable_status_use_injected_runner_and_isolated_home(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "Rill home with spaces 中文"
    home.mkdir()
    # Keep macOS/Linux registration targets inside tmp_path so the test never writes into the real user profile.
    orig_paths = autostart._paths

    def isolated_paths(base: Path) -> dict:
        base = Path(base)
        out = orig_paths(base)
        out["mac_plist"] = base / "Library" / "LaunchAgents" / f"{autostart.LAUNCH_LABEL}.plist"
        out["linux_unit"] = base / ".config" / "systemd" / "user" / autostart.UNIT_NAME
        return out

    monkeypatch.setattr(autostart, "_paths", isolated_paths)
    # Windows
    runner = _FakeRunner(0)
    res = autostart.enable_autostart(home, system="Windows", runner=runner)
    launcher = Path(res["target"])
    assert res["ok"] and launcher.is_file() and str(home.resolve()) in launcher.read_text(encoding="utf-8")
    assert runner.calls[0][:2] == ["schtasks", "/Create"]
    st = autostart.autostart_status(home, system="Windows", runner=runner)
    assert st["installed"] and st["enabled"]
    off = autostart.disable_autostart(home, system="Windows", runner=runner)
    assert off["ok"] and not launcher.exists()
    assert runner.calls[-1][:3] == ["schtasks", "/Delete", "/TN"]
    st2 = autostart.autostart_status(home, system="Windows", runner=_FakeRunner(1))
    assert st2["installed"] is False and st2["enabled"] is False
    # macOS
    mac_runner = _FakeRunner(0)
    res_mac = autostart.enable_autostart(home, system="macos", runner=mac_runner)
    plist_path = Path(res_mac["target"])
    assert res_mac["ok"] and plist_path.is_file()
    st_mac = autostart.autostart_status(home, system="macos", runner=mac_runner)
    assert st_mac["enabled"] is True
    off_mac = autostart.disable_autostart(home, system="macos", runner=mac_runner)
    assert off_mac["ok"] and not plist_path.exists()
    assert ["launchctl", "unload", "-w", str(plist_path)] in mac_runner.calls
    # Linux
    linux_runner = _FakeRunner(0, stdout="enabled\n")
    res_lin = autostart.enable_autostart(home, system="linux", runner=linux_runner)
    unit = Path(res_lin["target"])
    assert res_lin["ok"] and unit.is_file()
    assert ["systemctl", "--user", "daemon-reload"] in linux_runner.calls
    st_lin = autostart.autostart_status(home, system="linux", runner=_FakeRunner(0, stdout="enabled\n"))
    assert st_lin["enabled"] is True
    st_lin_off = autostart.autostart_status(home, system="linux", runner=_FakeRunner(1, stdout="disabled\n"))
    assert st_lin_off["enabled"] is False
    autostart.disable_autostart(home, system="linux", runner=linux_runner)
    assert not unit.exists()
    # dry-run performs no writes and no commands
    dry_home = tmp_path / "dry"
    dry_home.mkdir()
    dry_runner = _FakeRunner(0)
    dry = autostart.enable_autostart(dry_home, system="linux", runner=dry_runner, dry_run=True)
    assert dry["dry_run"] is True and dry_runner.calls == []
    assert not Path(dry["target"]).exists()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_schedules_cli_lifecycle_and_immediate_run(tmp_path: Path, monkeypatch, capsys) -> None:
    from rill.cli import main as cli_main

    home, ws = tmp_path / "home", tmp_path / "ws"
    monkeypatch.setenv("RILL_HOME", str(home))
    ws.mkdir(parents=True)
    ModelRegistry(home=home, workspace=ws).add_model(
        alias="offline", model="demo", api_base="http://127.0.0.1:9/v1", free=True, set_as_default=True,
    )
    assert cli_main(["schedules", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 0
    rc = cli_main(["schedules", "create", "--task", "Daily report", "--workdir", str(ws),
                   "--every", "30s", "--per-run-cost", "0.5", "--total-budget", "5",
                   "--provider", "offline", "--profile", "neutral", "--json"])
    assert rc == 0, capsys.readouterr().err
    sched = json.loads(capsys.readouterr().out)
    sid = sched["schedule_id"]
    assert sched["kind"] == "interval" and sched["every_s"] == 30
    assert sched["per_run_cost_usd"] == 0.5 and sched["total_budget_usd"] == 5.0
    assert sched["timezone"] == "UTC"
    assert cli_main(["schedules", "list", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["schedules"]
    assert len(rows) == 1 and rows[0]["schedule_id"] == sid and rows[0]["next_run_at"] is not None
    assert cli_main(["schedules", "show", sid, "--json"]) == 0
    detail = json.loads(capsys.readouterr().out)
    assert detail["per_run_cost_usd"] == 0.5 and detail["runs_count"] == 0
    assert cli_main(["schedules", "update", sid, "--title", "Renamed", "--per-run-cost", "1.5"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert cli_main(["schedules", "update", sid]) == 1
    assert "没有需要更新的字段" in capsys.readouterr().err
    assert cli_main(["schedules", "disable", sid]) == 0
    capsys.readouterr()
    assert cli_main(["schedules", "show", sid, "--json"]) == 0
    detail = json.loads(capsys.readouterr().out)
    assert detail["enabled"] is False and detail["next_run_at"] is None and detail["title"] == "Renamed"
    assert cli_main(["schedules", "enable", sid]) == 0
    capsys.readouterr()
    with FakeModelServer(lambda _i, _b: {"content": "[CAMPAIGN_COMPLETE]"}) as srv:
        ModelRegistry(home=home, workspace=ws).add_model(
            alias="offline", model="demo", api_base=srv.url, free=True, set_as_default=True,
        )
        assert cli_main(["schedules", "run", sid]) == 0
        run = json.loads(capsys.readouterr().out)
        assert run["trigger"] == "manual" and run["task_id"]
        wait_for(lambda: task_status(home, run["task_id"]) == "waiting_approval", timeout=40,
                 message=f"status={task_status(home, run['task_id'])}")
    assert cli_main(["schedules", "remove", sid]) == 0
    assert json.loads(capsys.readouterr().out)["removed"] is True
    assert cli_main(["schedules", "remove", sid]) == 1


def test_worker_autostart_cli_dry_run_and_status(tmp_path: Path, monkeypatch, capsys) -> None:
    from rill.cli import main as cli_main

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))
    assert cli_main(["worker", "autostart", "enable", "--dry-run", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] is True and plan["files"] and plan["commands"]
    assert not Path(plan["target"]).exists()
    assert cli_main(["worker", "autostart", "disable", "--dry-run", "--json"]) == 0
    off = json.loads(capsys.readouterr().out)
    assert off["dry_run"] is True

def test_schedule_validates_delivery_before_dispatch(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "home")
    data = _sched_data(tmp_path, kind="daily", time="09:00")
    for invalid in [[{}], [{"kind": "json_schema", "path": "out.json"}], [{"kind": "file_nonempty"}]]:
        with pytest.raises(ValueError):
            store.create({**data, "delivery_checks": invalid})
    assert not store.list_schedules()
    checks = [{"kind": "json_schema", "path": "out.json", "required_keys": ["items"]}]
    saved = store.create({**data, "delivery_checks": checks})
    with pytest.raises(ValueError):
        store.update(saved["schedule_id"], {"acceptance": "json_valid", "deliverable": "out.json"})
    assert store.list_schedules()[0]["delivery_checks"] == checks
