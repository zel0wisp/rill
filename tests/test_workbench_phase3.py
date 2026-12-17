"""HTTP integration tests for Phase 3 Workbench endpoints (PR #17 / T18).

All servers bind loopback on a random port and run fully offline against a temporary
RILL_HOME. Autostart registration is never executed against the real system here:
status checks use a fake runner and enable/disable are only exercised through
`dry_run` (or, on Windows only, a fake runner + temp launcher file).
"""
from __future__ import annotations

import json
import platform
import sys
import time
from pathlib import Path

import pytest
import requests

from rill.core.lifecycle import TaskRecord
from rill.service import RillService
from test_workbench_backend import _live_workbench_server


def _write_state(state_path: Path, rec: TaskRecord) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(rec.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")


def _seed_task(
    home: Path,
    svc: RillService,
    idx: int,
    *,
    status: str = "completed",
    kind: str = "run",
    interaction_mode: str = "autonomous",
    title: str | None = None,
    updated_at: float | None = None,
    summary: dict | None = None,
) -> str:
    from rill.service.recovery import recovery_path, save_retry_state

    tid = f"task-{idx:04d}-{kind}"
    sess = home / "sessions" / tid
    meta = sess / ("campaign_meta" if kind == "campaign" else "rill_meta")
    state_path = meta / "task_state.json"
    ts = 10_000.0 + idx
    rec = TaskRecord(
        task_id=tid,
        kind=kind,
        title=title or f"Task title {idx}",
        objective=f"Objective for task {idx}",
        workdir=str(home / "ws"),
        session_dir=str(sess),
        profile="neutral",
        mode="audit",
        provider_alias="offline",
        model_id="demo-local",
        status=status,
        created_at=ts,
        updated_at=updated_at if updated_at is not None else ts,
        started_at=ts,
        ended_at=ts + 5,
        interaction_mode=interaction_mode,
        summary=summary or {"turns": 1, "cost_usd": 0.01, "cost_known": True, "elapsed_s": 5.0},
    )
    _write_state(state_path, rec)
    # TaskLifecycleStore stamps updated_at on write; rewrite to keep deterministic ordering.
    rec.updated_at = updated_at if updated_at is not None else ts
    _write_state(state_path, rec)
    save_retry_state(recovery_path(state_path), {"task_id": tid, "attempts": 0, "history": []})
    svc.store.register(rec, state_path=state_path, events_path=sess / "events.jsonl")
    return tid


# ---------------------------------------------------------------------------
# T18: server-side filtering & pagination beyond the first 100 tasks
# ---------------------------------------------------------------------------

def test_t18_task_list_server_side_filter_and_pagination(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from rill.workbench import create_workbench_app

    home = tmp_path / "rill_home"
    monkeypatch.setenv("RILL_HOME", str(home))
    svc = RillService(home=home)
    active_statuses = ["pending", "running", "settling"]
    oldest_title = "NEEDLE-最早的独特任务标题-alphamarker"
    for i in range(130):
        kind = "campaign" if i % 4 == 0 else "run"
        if i in (5, 64, 129):
            status = active_statuses[i % 3]
        elif i % 7 == 0:
            status = "failed"
        else:
            status = "completed"
        _seed_task(
            home, svc, i, status=status, kind=kind,
            title=oldest_title if i == 0 else f"Task title {i}",
            updated_at=5000.0 + i,  # task 0 is the OLDEST (far outside the latest 100)
        )

    app = create_workbench_app(service=svc)
    with _live_workbench_server(app) as base:
        # Default page: newest first, legacy `count/tasks` kept plus pagination metadata.
        r = requests.get(f"{base}/api/v1/tasks", timeout=10).json()
        assert r["count"] == 50 and r["limit"] == 50 and r["offset"] == 0
        assert r["total"] == 130 and r["has_more"] is True
        assert len(r["tasks"]) == 50
        assert r["tasks"][0]["task_id"] == "task-0129-run"
        assert r["tasks"][-1]["task_id"] == "task-0080-campaign"
        assert r["tasks"][1]["task_id"] == "task-0128-campaign"

        # Older task beyond the first 100 is found by server-side search (not client-side filtering).
        found = requests.get(f"{base}/api/v1/tasks", params={"q": "alphamarker"}, timeout=10).json()
        assert found["total"] == 1 and found["has_more"] is False
        assert found["tasks"][0]["task_id"] == "task-0000-campaign"
        assert found["tasks"][0]["title"] == oldest_title

        # Search is case-insensitive and matches task id / objective too.
        by_id = requests.get(f"{base}/api/v1/tasks", params={"q": "TASK-0042"}, timeout=10).json()
        assert [t["task_id"] for t in by_id["tasks"]] == ["task-0042-run"]
        by_obj = requests.get(f"{base}/api/v1/tasks", params={"q": "objective for task 77"}, timeout=10).json()
        assert [t["task_id"] for t in by_obj["tasks"]] == ["task-0077-run"]

        # Group filter: automation = campaign tasks, history = non-campaign tasks.
        auto = requests.get(f"{base}/api/v1/tasks", params={"group": "automation", "limit": 200}, timeout=10).json()
        assert auto["total"] == 33 and all(t["kind"] == "campaign" for t in auto["tasks"])
        hist = requests.get(f"{base}/api/v1/tasks", params={"group": "history", "limit": 200}, timeout=10).json()
        assert hist["total"] == 97 and all(t["kind"] == "run" for t in hist["tasks"])
        all_group = requests.get(f"{base}/api/v1/tasks", params={"group": "all", "limit": 1}, timeout=10).json()
        assert all_group["total"] == 130

        # Status filter, including the `active` alias for in-flight tasks.
        active = requests.get(f"{base}/api/v1/tasks", params={"status": "active", "limit": 200}, timeout=10).json()
        assert active["total"] == 3
        assert {t["task_id"] for t in active["tasks"]} == {
            "task-0005-run", "task-0064-campaign", "task-0129-run",
        }
        assert all(t["status"] in active_statuses for t in active["tasks"])
        failed = requests.get(f"{base}/api/v1/tasks", params={"status": "failed", "limit": 200}, timeout=10).json()
        assert failed["total"] == sum(1 for i in range(130) if i not in (5, 64, 129) and i % 7 == 0)
        assert all(t["status"] == "failed" for t in failed["tasks"])

        # Combined filters: group + status + q.
        combo = requests.get(
            f"{base}/api/v1/tasks",
            params={"group": "history", "status": "failed", "q": "task 7", "limit": 100},
            timeout=10,
        ).json()
        assert combo["total"] >= 1
        assert all(t["kind"] == "run" and t["status"] == "failed" for t in combo["tasks"])
        assert all("task 7" in (t["title"] + " " + str(t.get("objective")) + " " + t["task_id"]).lower()
                   for t in combo["tasks"])

        # Pagination pages are disjoint, complete, and report has_more correctly.
        seen: list[str] = []
        offset = 0
        while True:
            page = requests.get(f"{base}/api/v1/tasks", params={"limit": 40, "offset": offset}, timeout=10).json()
            assert page["offset"] == offset and page["limit"] == 40 and page["total"] == 130
            seen.extend(t["task_id"] for t in page["tasks"])
            if not page["has_more"]:
                break
            offset += 40
        assert len(seen) == 130 and len(set(seen)) == 130
        assert seen[0] == "task-0129-run" and seen[-1] == "task-0000-campaign"
        tail = requests.get(f"{base}/api/v1/tasks", params={"limit": 50, "offset": 100}, timeout=10).json()
        assert tail["count"] == 30 and tail["has_more"] is False and tail["total"] == 130
        beyond = requests.get(f"{base}/api/v1/tasks", params={"limit": 50, "offset": 500}, timeout=10).json()
        assert beyond["count"] == 0 and beyond["total"] == 130 and beyond["has_more"] is False

        # Legacy single-param call still works (status + limit).
        legacy = requests.get(f"{base}/api/v1/tasks", params={"status": "completed", "limit": 10}, timeout=10).json()
        assert legacy["count"] == 10 and all(t["status"] == "completed" for t in legacy["tasks"])

        # Invalid query parameters are rejected, not silently ignored.
        assert requests.get(f"{base}/api/v1/tasks", params={"group": "bogus"}, timeout=10).status_code == 422
        assert requests.get(f"{base}/api/v1/tasks", params={"limit": 0}, timeout=10).status_code == 422
        assert requests.get(f"{base}/api/v1/tasks", params={"offset": -1}, timeout=10).status_code == 422
        assert requests.get(f"{base}/api/v1/tasks", params={"kind": "nope"}, timeout=10).status_code == 422


# ---------------------------------------------------------------------------
# Task detail: stage / checkpoint / retry history fields
# ---------------------------------------------------------------------------

def test_task_detail_exposes_stage_checkpoint_budget_and_recovery_history(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from rill.service.manager import RillService as ManagerService
    from rill.service.recovery import recovery_path, save_retry_state
    from rill.workbench import create_workbench_app

    home = tmp_path / "rill_home"
    monkeypatch.setenv("RILL_HOME", str(home))
    svc = ManagerService(home=home)
    tid = "task-retry-001"
    sess = home / "sessions" / tid
    meta = sess / "campaign_meta"
    state_path = meta / "task_state.json"
    rec = TaskRecord(
        task_id=tid, kind="campaign", title="异常恢复示例", objective="验证任务详情字段",
        workdir=str(home / "ws"), session_dir=str(sess), profile="neutral", mode="audit",
        status="paused", status_reason="paused after failure", max_cost_usd=5.0,
        created_at=1000.0, updated_at=1030.0, started_at=1000.0, ended_at=None,
        interaction_mode="autonomous",
        summary={"turns": 3, "cost_usd": 0.42, "cost_known": True, "elapsed_s": 30.0,
                 "cancel_reason": "worker_shutdown",
                 "recovery_reason": "worker_shutdown"},
    )
    _write_state(state_path, rec)
    # Checkpoint: two completed waves.
    (meta / "campaign_state.json").write_text(json.dumps({
        "waves": [{"wave": 1}, {"wave": 2}], "last_completed_wave": 2, "handoff_text": "ok",
    }, ensure_ascii=False), encoding="utf-8")
    # Retry bookkeeping: attempts, next retry, failure + history.
    save_retry_state(recovery_path(state_path), {
        "task_id": tid, "attempts": 2, "next_retry_at": 1050.0,
        "last_failure": {"kind": "rate_limited", "message": "429 Too Many Requests", "ts": 1020.0},
        "history": [
            {"ts": 1010.0, "kind": "provider_unavailable", "message": "503 upstream"},
            {"ts": 1020.0, "kind": "rate_limited", "message": "429 Too Many Requests"},
        ],
    })
    svc.store.register(rec, state_path=state_path, events_path=sess / "events.jsonl")

    app = create_workbench_app(service=svc)
    with _live_workbench_server(app) as base:
        snap = requests.get(f"{base}/api/v1/tasks/{tid}", timeout=10).json()
        assert snap["stage"]
        assert snap["elapsed_s"] == 30.0
        assert snap["used_budget_usd"] == 0.42
        assert snap["cost_known"] is True
        assert snap["max_cost_usd"] == 5.0
        assert snap["attempts"] == 2
        assert snap["next_retry_at"] == 1050.0
        rec_view = snap["recovery"]
        assert rec_view["category"] == "worker_interrupted"
        assert rec_view["auto_retry"] is True
        assert rec_view["attempts"] == 2
        assert rec_view["next_retry_at"] == 1050.0
        assert rec_view["last_failure"]["message"] == "429 Too Many Requests"
        assert rec_view["history_count"] == 2
        assert [h["kind"] for h in rec_view["history"]] == ["provider_unavailable", "rate_limited"]
        cp = snap["checkpoint"]
        assert cp["exists"] is True and cp["valid"] is True
        assert cp["waves"] == 2 and cp["last_completed_wave"] == 2
        # Existing snapshot fields remain intact (backward compatibility).
        assert snap["task"]["task_id"] == tid
        assert "dual_graph_summary" in snap and "goal_summary" in snap


# ---------------------------------------------------------------------------
# Worker / budget / schedule / autostart endpoints
# ---------------------------------------------------------------------------

def _fake_runner(args, *, timeout=20.0):
    import subprocess

    return subprocess.CompletedProcess(args, returncode=1, stdout="", stderr="not registered")


def test_worker_config_logs_and_autostart_dry_run_endpoints(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from rill.service import autostart as autostart_mod
    from rill.workbench import create_workbench_app

    home = tmp_path / "rill home 空格 中文"
    ws = tmp_path / "repo"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))
    # Never run real schtasks/launchctl/systemctl in tests.
    monkeypatch.setattr(autostart_mod, "_default_runner", _fake_runner)

    app = create_workbench_app(service=RillService(home=home))
    with _live_workbench_server(app) as base:
        st = requests.get(f"{base}/api/v1/worker/status", timeout=10).json()
        assert st["online"] is False and st["state"] in ("offline", "stopped")
        assert st["queue_length"] == 0 and st["active_count"] == 0
        assert st["max_concurrent_tasks"] >= 1 and st["max_concurrent_tasks_per_workspace"] >= 1
        assert st["auto_recover"] is True and st["max_retries"] >= 1
        assert "budget" in st and st["budget"]["exhausted"] is False
        assert "autostart" in st and st["autostart"]["enabled"] is False
        # No credentials/config secrets leak through status.
        blob = json.dumps(st)
        assert "api_key" not in blob.lower()

        # Dry-run start never spawns a process.
        started = requests.post(f"{base}/api/v1/worker/start", params={"dry_run": "true"}, timeout=10)
        assert started.status_code == 200, started.text
        body = started.json()
        assert body["dry_run"] is True and "rill.service.daemon" in body["command"]
        assert body["env"]["RILL_HOME"] == str(home.resolve())
        assert requests.get(f"{base}/api/v1/worker/status", timeout=10).json()["online"] is False

        # Stopping a worker that is not running is a safe no-op.
        stop = requests.post(f"{base}/api/v1/worker/stop", json={"force": False}, timeout=10).json()
        assert stop["ok"] is True and stop["stopped"] is False and stop["reason"] == "not_running"

        logs = requests.get(f"{base}/api/v1/worker/logs", params={"lines": 50}, timeout=10).json()
        assert isinstance(logs["lines"], list) and logs["path"].endswith("worker.log")

        cfg = requests.get(f"{base}/api/v1/worker/config", timeout=10).json()
        assert cfg["config"]["worker"]["max_concurrent_tasks"] == 1
        assert cfg["config"]["budget"]["timezone"] == "UTC"
        assert "api_key" not in json.dumps(cfg).lower()

        upd = requests.put(
            f"{base}/api/v1/worker/config",
            json={"worker": {"max_concurrent_tasks": 3, "auto_recover": False},
                  "recovery": {"auto_resume_interrupted": True}},
            timeout=10,
        )
        assert upd.status_code == 200, upd.text
        assert upd.json()["restart_required"] is True
        assert upd.json()["config"]["worker"]["max_concurrent_tasks"] == 3
        assert upd.json()["config"]["worker"]["auto_recover"] is False
        assert upd.json()["config"]["recovery"]["auto_resume_interrupted"] is True
        st2 = requests.get(f"{base}/api/v1/worker/status", timeout=10).json()
        assert st2["max_concurrent_tasks"] == 3 and st2["auto_recover"] is False

        # Invalid config is rejected and not persisted.
        bad = requests.put(f"{base}/api/v1/worker/config", json={"worker": {"max_concurrent_tasks": 0}}, timeout=10)
        assert bad.status_code == 400
        bad_tz = requests.put(f"{base}/api/v1/worker/config", json={"budget": {"timezone": "Not/AZone"}}, timeout=10)
        assert bad_tz.status_code == 400
        bad_key = requests.put(f"{base}/api/v1/worker/config", json={"bogus": {}}, timeout=10)
        assert bad_key.status_code == 422
        empty = requests.put(f"{base}/api/v1/worker/config", json={}, timeout=10)
        assert empty.status_code == 400
        assert requests.get(f"{base}/api/v1/worker/config", timeout=10).json()["config"]["worker"]["max_concurrent_tasks"] == 3

        # Autostart: plan + status (fake runner), and dry-run enable/disable without side effects.
        auto = requests.get(f"{base}/api/v1/worker/autostart", timeout=10).json()
        assert auto["plan"]["supported"] is True
        assert auto["plan"]["admin_required"] is False
        assert auto["status"]["enabled"] is False
        assert auto["plan"]["method"]
        target = Path(auto["plan"]["target"])
        existed_before = target.exists()

        dry_enable = requests.post(f"{base}/api/v1/worker/autostart/enable", json={"dry_run": True}, timeout=10)
        assert dry_enable.status_code == 200, dry_enable.text
        assert dry_enable.json()["dry_run"] is True and dry_enable.json()["ok"] is True
        assert target.exists() == existed_before
        dry_disable = requests.post(f"{base}/api/v1/worker/autostart/disable", json={"dry_run": True}, timeout=10)
        assert dry_disable.status_code == 200 and dry_disable.json()["dry_run"] is True
        assert target.exists() == existed_before

        if sys.platform == "win32":
            # Windows-only controlled write: launcher lives under the temp RILL_HOME and the
            # registration command is intercepted by the fake runner.
            en = requests.post(f"{base}/api/v1/worker/autostart/enable", json={"dry_run": False}, timeout=10)
            assert en.status_code == 200, en.text
            assert en.json()["ok"] is False  # fake runner returns rc=1 -> reported honestly
            assert en.json()["command_results"][0]["returncode"] == 1
            # Installing the launcher file is harmless (inside temp home); status command
            # (fake runner, rc=1) still reports "not enabled".
            launcher = home / "worker" / "autostart_launcher.cmd"
            assert launcher.is_file()
            content = launcher.read_text(encoding="utf-8")
            assert "rill.service.daemon" in content and "sk-" not in content and "api_key" not in content.lower()
            dis = requests.post(f"{base}/api/v1/worker/autostart/disable", json={"dry_run": False}, timeout=10)
            assert dis.status_code == 200 and dis.json()["ok"] is True
            assert str(launcher) in dis.json()["removed_files"]


def test_global_budget_endpoints_reflect_shared_ledger(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from rill.core.budget import GlobalBudgetLedger
    from rill.workbench import create_workbench_app

    home = tmp_path / "rill_home"
    monkeypatch.setenv("RILL_HOME", str(home))
    app = create_workbench_app(service=RillService(home=home))
    with _live_workbench_server(app) as base:
        initial = requests.get(f"{base}/api/v1/budget", timeout=10).json()
        assert initial["summary"]["daily_limit_usd"] is None
        assert initial["summary"]["monthly_limit_usd"] is None
        assert initial["summary"]["exhausted"] is False
        assert initial["settings"]["timezone"] == "UTC"

        upd = requests.put(
            f"{base}/api/v1/budget",
            json={"daily_limit_usd": 1.5, "monthly_limit_usd": 20, "timezone": "Asia/Shanghai",
                  "unknown_pricing_policy": "block"},
            timeout=10,
        )
        assert upd.status_code == 200, upd.text
        body = upd.json()
        assert body["settings"]["daily_limit_usd"] == 1.5
        assert body["summary"]["timezone"] == "Asia/Shanghai"
        assert body["summary"]["day"]["limit_usd"] == 1.5
        assert body["summary"]["month"]["limit_usd"] == 20.0
        assert body["summary"]["exhausted"] is False

        # Cross-process style write directly to the shared ledger is visible via HTTP.
        ledger = GlobalBudgetLedger.from_home(home)
        res = ledger.reserve("chat", estimated_usd=0.25, cost_known=True, task_id="task-from-worker", now=time.time())
        assert res.ok is True
        ledger.settle("chat", actual_usd=0.75, cost_known=True, reservation_id=res.reservation_id,
                      task_id="task-from-worker", now=time.time())

        got = requests.get(f"{base}/api/v1/budget", timeout=10).json()
        assert got["summary"]["day"]["settled_usd"] == pytest.approx(0.75)
        assert got["summary"]["today_remaining_usd"] == pytest.approx(0.75)
        entries = requests.get(f"{base}/api/v1/budget/entries", params={"limit": 10}, timeout=10).json()
        assert len(entries["entries"]) == 1
        entry = entries["entries"][0]
        assert entry["task_id"] == "task-from-worker"
        assert entry["actual_usd"] == pytest.approx(0.75)

        # Exhaust the daily budget -> reported honestly and new paid reservations are blocked.
        ex = requests.put(f"{base}/api/v1/budget", json={"daily_limit_usd": 0.5}, timeout=10).json()
        assert ex["summary"]["exhausted"] is True
        assert "daily" in (ex["summary"]["exhausted_reason"] or "")
        blocked = GlobalBudgetLedger.from_home(home).reserve(
            "chat", estimated_usd=0.1, cost_known=True, task_id="task-blocked", now=time.time(),
        )
        assert blocked.ok is False

        # Clearing a limit (explicit null) lifts exhaustion.
        cleared = requests.put(f"{base}/api/v1/budget", json={"daily_limit_usd": None}, timeout=10).json()
        assert cleared["settings"]["daily_limit_usd"] is None
        assert cleared["summary"]["exhausted"] is False

        # Validation.
        assert requests.put(f"{base}/api/v1/budget", json={"daily_limit_usd": -1}, timeout=10).status_code == 422
        assert requests.put(f"{base}/api/v1/budget", json={"timezone": "No/Where"}, timeout=10).status_code == 400
        assert requests.put(f"{base}/api/v1/budget", json={}, timeout=10).status_code == 400
        assert requests.put(f"{base}/api/v1/budget", json={"unknown": 1}, timeout=10).status_code == 422


def test_schedule_endpoints_crud_and_manual_run(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from rill.service.scheduler import Scheduler
    from rill.workbench import create_workbench_app

    home = tmp_path / "rill_home"
    ws = tmp_path / "repo"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))

    calls: list[dict] = []

    def fake_fire(self, sched, *, scheduled_for, trigger):
        calls.append({"schedule_id": sched["schedule_id"], "trigger": trigger, "scheduled_for": scheduled_for})
        return {"run_id": "run-fake001", "scheduled_for": scheduled_for, "trigger": trigger,
                "status": "fired", "task_id": None, "error": None}

    monkeypatch.setattr(Scheduler, "_execute_fire", fake_fire)

    app = create_workbench_app(service=RillService(home=home))
    with _live_workbench_server(app) as base:
        payload = {
            "title": "每日报告",
            "task": "生成每日报告",
            "workdir": str(ws),
            "kind": "daily",
            "time": "09:00",
            "timezone": "Asia/Shanghai",
            "per_run_cost_usd": 0.5,
            "total_budget_usd": 5.0,
            "misfire_policy": "skip",
        }
        created = requests.post(f"{base}/api/v1/schedules", json=payload, timeout=10)
        assert created.status_code == 201, created.text
        sched = created.json()
        sid = sched["schedule_id"]
        assert sid.startswith("sch-")
        assert sched["title"] == "每日报告" and sched["kind"] == "daily"
        assert sched["enabled"] is True and sched["timezone"] == "Asia/Shanghai"
        assert sched["next_run_at"] is not None and sched["next_run_at"] > time.time()
        assert sched["per_run_cost_usd"] == 0.5 and sched["total_budget_usd"] == 5.0
        assert sched["spent_usd"] == 0.0 and sched["remaining_budget_usd"] == 5.0
        assert sched["runs"] == [] and sched["runs_count"] == 0

        listed = requests.get(f"{base}/api/v1/schedules", timeout=10).json()
        assert listed["count"] == 1 and listed["schedules"][0]["schedule_id"] == sid

        got = requests.get(f"{base}/api/v1/schedules/{sid}", timeout=10).json()
        assert got["schedule_id"] == sid and got["task"] == "生成每日报告"

        # Edit only affects future firings; schedule id and history stay stable.
        updated = requests.put(
            f"{base}/api/v1/schedules/{sid}",
            json={"title": "每日报告 v2", "per_run_cost_usd": 0.75, "time": "10:30"},
            timeout=10,
        )
        assert updated.status_code == 200, updated.text
        u = updated.json()
        assert u["schedule_id"] == sid and u["title"] == "每日报告 v2"
        assert u["per_run_cost_usd"] == 0.75 and u["time"] == "10:30"
        assert u["created_at"] == sched["created_at"]

        disabled = requests.post(f"{base}/api/v1/schedules/{sid}/disable", timeout=10).json()
        assert disabled["enabled"] is False and disabled["next_run_at"] is None
        enabled = requests.post(f"{base}/api/v1/schedules/{sid}/enable", timeout=10).json()
        assert enabled["enabled"] is True and enabled["next_run_at"] is not None

        # Manual run goes through the real Scheduler.manual_run budget checks;
        # only the task-spawning step is faked so no child process is started.
        ran = requests.post(f"{base}/api/v1/schedules/{sid}/run", timeout=10)
        assert ran.status_code == 200, ran.text
        assert ran.json()["run_id"] == "run-fake001" and ran.json()["trigger"] == "manual"
        assert calls and calls[0]["schedule_id"] == sid and calls[0]["trigger"] == "manual"

        runs = requests.get(f"{base}/api/v1/schedules/{sid}/runs", timeout=10).json()
        assert runs["schedule_id"] == sid and runs["runs_count"] == 0

        # Validation errors are 400, unknown ids are 404.
        assert requests.post(f"{base}/api/v1/schedules", json={**payload, "time": None}, timeout=10).status_code == 400
        assert requests.post(f"{base}/api/v1/schedules", json={**payload, "timezone": "Bad/Zone"}, timeout=10).status_code == 400
        assert requests.post(f"{base}/api/v1/schedules", json={**payload, "bogus": 1}, timeout=10).status_code == 400
        no_budget = {k: v for k, v in payload.items() if k != "per_run_cost_usd"}
        assert requests.post(f"{base}/api/v1/schedules", json=no_budget, timeout=10).status_code == 400
        assert requests.get(f"{base}/api/v1/schedules/sch-missing", timeout=10).status_code == 404
        assert requests.put(f"{base}/api/v1/schedules/sch-missing", json={"title": "x"}, timeout=10).status_code == 404
        assert requests.post(f"{base}/api/v1/schedules/sch-missing/run", timeout=10).status_code == 404
        assert requests.delete(f"{base}/api/v1/schedules/sch-missing", timeout=10).status_code == 404

        deleted = requests.delete(f"{base}/api/v1/schedules/{sid}", timeout=10)
        assert deleted.status_code == 200 and deleted.json()["ok"] is True
        assert requests.get(f"{base}/api/v1/schedules/{sid}", timeout=10).status_code == 404
        assert requests.get(f"{base}/api/v1/schedules", timeout=10).json()["count"] == 0
