"""Phase 3 P0-2: failure classification, bounded retries, checkpoint integrity and recovery tests."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from _offline_model import FakeModelServer, register_model, task_status, wait_for
from test_resident_worker import _autonomous, _claim, _enqueue_queued, _write_cfg

from rill.campaign import CampaignConfig, run_campaign
from rill.core.lifecycle import TaskLifecycleStore, TaskRecord
from rill.service import daemon as worker_daemon
from rill.service import recovery
from rill.service.daemon import WorkerDaemon, is_pid_alive
from rill.service.manager import RillService
from rill.service.worker import AutomationQueue
from rill.service.store import TaskRegistryStore
from rill.service.worker_config import load_worker_config, save_worker_config


# ---------------------------------------------------------------------------
# Unit tests: classification and retry policy
# ---------------------------------------------------------------------------

def test_failure_classification_covers_all_required_categories() -> None:
    assert recovery.classify_failure(raw_status="error", error="HTTP 401 invalid api key") == "auth_failed"
    assert recovery.classify_failure(stop_reason="rate_limit_exceeded 429 too many requests") == "rate_limited"
    assert recovery.classify_failure(raw_status="error", error="HTTP 503 service unavailable") == "provider_unavailable"
    assert recovery.classify_failure(raw_status="stopped_max_cost", stop_reason="max_cost") == "budget_exhausted"
    assert recovery.classify_failure(status_reason="检查点损坏，无法恢复") == "checkpoint_corrupt"
    assert recovery.classify_failure(raw_status="error", error="unexpected") == "execution_failed"


def test_decide_retry_respects_started_state_auth_budget_and_max_retries() -> None:
    cfg = {"max_retries": 3, "retry_backoff_base_s": 5.0, "retry_backoff_max_s": 60.0}
    # Transient failure before execution: bounded exponential backoff.
    d1 = recovery.decide_retry("provider_unavailable", 0, cfg, started=False)
    assert d1["auto_retry"] is True and d1["delay_s"] == 5.0
    assert recovery.decide_retry("provider_unavailable", 1, cfg, started=False)["delay_s"] == 10.0
    assert recovery.decide_retry("provider_unavailable", 2, cfg, started=False)["delay_s"] == 20.0
    exhausted = recovery.decide_retry("provider_unavailable", 3, cfg, started=False)
    assert exhausted["auto_retry"] is False and exhausted["delay_s"] is None
    assert "最大自动重试次数" in exhausted["reason"]
    # A started task may have external side effects: no automatic replay.
    started = recovery.decide_retry("provider_unavailable", 0, cfg, started=True)
    assert started["retryable"] is True and started["auto_retry"] is False
    assert "手动恢复" in started["reason"]
    # Non-retryable categories.
    for kind in ("auth_failed", "budget_exhausted", "checkpoint_corrupt", "user_stopped", "user_paused",
                 "completed", "waiting_approval"):
        res = recovery.decide_retry(kind, 0, cfg, started=False)
        assert res["auto_retry"] is False and res["retryable"] is False
    # Rate limiting respects server Retry-After within the cap.
    rl = recovery.decide_retry("rate_limited", 0, cfg, started=False, retry_after_s=2.5)
    assert rl["auto_retry"] is True and rl["delay_s"] == 2.5
    capped = recovery.decide_retry("rate_limited", 0, {**cfg, "max_retries": 5}, started=False, retry_after_s=999.0)
    assert capped["delay_s"] == 60.0


def test_record_failure_bounds_history_and_attempts(tmp_path: Path) -> None:
    state_path = tmp_path / "campaign_meta" / "task_state.json"
    state_path.parent.mkdir(parents=True)
    for i in range(recovery.MAX_HISTORY + 5):
        recovery.record_failure(
            state_path, task_id="camp-1", kind="provider_unavailable", message=f"err {i}",
            retryable=True, auto_retry=True, delay_s=1.0, next_retry_at=1000.0 + i,
        )
    state = recovery.load_retry_state(state_path)
    assert state["attempts"] == recovery.MAX_HISTORY + 5
    assert len(state["history"]) == recovery.MAX_HISTORY
    recovery.clear_retry_state(state_path)
    cleared = recovery.load_retry_state(state_path)
    assert cleared["attempts"] == 0 and cleared["next_retry_at"] is None


def test_recovery_view_categories() -> None:
    def rec(status: str, **summary):
        return TaskRecord(task_id="camp-x", kind="campaign", title="t", objective="o", workdir=".",
                          session_dir=".", status=status, summary=summary)

    assert recovery.classify_task_outcome(rec("stopped"), recovery.default_retry_state())["category"] == "user_stopped"
    assert recovery.classify_task_outcome(rec("paused", cancel_reason="user_pause"), recovery.default_retry_state())["category"] == "user_paused"
    assert recovery.classify_task_outcome(rec("paused", cancel_reason="worker_shutdown"), recovery.default_retry_state())["category"] == "worker_interrupted"
    assert recovery.classify_task_outcome(rec("paused", raw_status="stopped_max_cost", stop_reason="max_cost"),
                                          recovery.default_retry_state())["category"] == "budget_exhausted"
    assert recovery.classify_task_outcome(rec("waiting_approval"), recovery.default_retry_state())["category"] == "waiting_approval"
    assert recovery.classify_task_outcome(rec("completed"), recovery.default_retry_state())["category"] == "completed"
    for category in ("completed", "waiting_approval", "user_stopped", "user_paused", "budget_exhausted"):
        r = rec({"completed": "completed", "waiting_approval": "waiting_approval"}.get(category, "paused"),
                cancel_reason=category if category in ("user_paused",) else None,
                raw_status="stopped_max_cost" if category == "budget_exhausted" else "")
        view = recovery.classify_task_outcome(r, recovery.default_retry_state())
        assert view["auto_retry"] is False


# ---------------------------------------------------------------------------
# T14: corrupt checkpoints never silently reset progress
# ---------------------------------------------------------------------------

def test_corrupt_checkpoint_resume_raises_explicit_error(tmp_path: Path) -> None:
    home, ws = tmp_path / "home", tmp_path / "ws"
    register_model(home, ws, "http://127.0.0.1:9/v1")
    svc = RillService(home=home)
    queue = AutomationQueue(svc)
    launches: list[str] = []
    queue._launch = lambda tid: launches.append(tid) or {"task_id": tid, "status": "pending"}  # type: ignore[method-assign]
    task_id = queue.enqueue(_autonomous(ws))["task_id"]
    launches.clear()  # ignore the enqueue-time launch; resume must not launch
    state = queue._state(task_id)
    state.transition("paused", expected="pending", reason="interrupted")
    checkpoint = Path(state.path).with_name("campaign_state.json")
    checkpoint.write_text('{"waves": [', encoding="utf-8")
    with pytest.raises(ValueError, match="检查点损坏"):
        queue.resume(task_id)
    assert state.load().status == "paused"
    assert launches == []
    # Health inspection reports the corruption explicitly as well.
    health = recovery.checkpoint_health(state.path)
    assert health["exists"] is True and health["valid"] is False and "损坏" in health["error"]
    view = recovery.classify_task_outcome(state.load(), recovery.load_retry_state(state.path))
    assert view["checkpoint"]["valid"] is False


def test_run_campaign_refuses_corrupt_checkpoint_on_resume(tmp_path: Path) -> None:
    camp = tmp_path / "camp"
    meta = camp / "campaign_meta"
    meta.mkdir(parents=True)
    (meta / "campaign_state.json").write_text("not-json", encoding="utf-8")
    cfg = CampaignConfig(task="x", workdir=tmp_path, campaign_dir=camp, sandbox="local", resume=True,
                         max_total_cost_usd=0.0, provider_preset="offline", config_home=tmp_path / "home")
    with pytest.raises(ValueError, match="检查点文件损坏"):
        run_campaign(cfg)


# ---------------------------------------------------------------------------
# Daemon retry bookkeeping (bounded, pre-start only)
# ---------------------------------------------------------------------------

def test_daemon_schedules_bounded_pretstart_retries_only(tmp_path: Path) -> None:
    home, ws = tmp_path / "home", tmp_path / "ws"
    ws.mkdir(parents=True)
    cfg = load_worker_config(home)
    cfg["worker"].update({"max_retries": 2, "retry_backoff_base_s": 0.05, "retry_backoff_max_s": 1.0})
    save_worker_config(home, cfg)
    daemon = WorkerDaemon(home, config=load_worker_config(home))
    task_id = "camp-pretest01"
    sess = home / "tasks" / task_id
    meta = sess / "campaign_meta"
    meta.mkdir(parents=True)
    state_path = meta / "task_state.json"
    rec = TaskRecord(task_id=task_id, kind="campaign", title="t", objective="o", workdir=str(ws),
                     session_dir=str(sess), status="failed", status_reason="模型服务暂时不可用 (HTTP 503)",
                     interaction_mode="autonomous", summary={"raw_status": "error", "stop_reason": "provider_unavailable"})
    assert rec.started_at is None
    TaskLifecycleStore(state_path, initial=rec)
    TaskRegistryStore(home=home).register(rec, state_path=state_path, events_path=meta / "events.jsonl")
    daemon._after_exit(task_id, 1)
    st1 = recovery.load_retry_state(state_path)
    assert st1["attempts"] == 1 and st1["next_retry_at"] is not None
    assert st1["last_failure"]["auto_retry"] is True and st1["last_failure"]["kind"] == "provider_unavailable"
    assert task_id in daemon._retry_after
    # Simulate the scheduled retry never changing the record (task stays failed before start).
    daemon._retry_after.pop(task_id, None)
    daemon._after_exit(task_id, 1)
    st2 = recovery.load_retry_state(state_path)
    assert st2["attempts"] == 2 and st2["next_retry_at"] is not None
    daemon._retry_after.pop(task_id, None)
    daemon._after_exit(task_id, 1)
    st3 = recovery.load_retry_state(state_path)
    assert st3["attempts"] == 2 and st3["next_retry_at"] is None
    assert st3["last_failure"]["auto_retry"] is False
    assert "最大自动重试次数" in st3["last_failure"]["message"]
    assert task_id not in daemon._retry_after


def test_daemon_never_auto_retries_a_started_task(tmp_path: Path) -> None:
    home, ws = tmp_path / "home", tmp_path / "ws"
    ws.mkdir(parents=True)
    daemon = WorkerDaemon(home, config=load_worker_config(home))
    task_id = "camp-started1"
    sess = home / "tasks" / task_id
    meta = sess / "campaign_meta"
    meta.mkdir(parents=True)
    state_path = meta / "task_state.json"
    rec = TaskRecord(task_id=task_id, kind="campaign", title="t", objective="o", workdir=str(ws),
                     session_dir=str(sess), status="pending", interaction_mode="autonomous")
    lc = TaskLifecycleStore(state_path, initial=rec)
    lc.transition("running")
    updated, _ = lc.transition("failed", reason="model error",
                               summary_update={"raw_status": "error", "stop_reason": "error"})
    assert updated.started_at is not None
    TaskRegistryStore(home=home).register(updated, state_path=state_path, events_path=meta / "events.jsonl")
    daemon._after_exit(task_id, 1)
    state = recovery.load_retry_state(state_path)
    assert state["attempts"] == 0 and state["next_retry_at"] is None
    assert state["last_failure"]["auto_retry"] is False
    assert "不会自动重试" in state["last_failure"]["message"] or "手动恢复" in state["last_failure"]["message"]
    assert task_id not in daemon._retry_after


# ---------------------------------------------------------------------------
# Real detached-process tests
# ---------------------------------------------------------------------------

def test_user_stop_is_never_auto_resumed_after_restart(tmp_path: Path) -> None:
    """T07: an explicit user stop stays stopped across worker restarts."""
    home, ws = tmp_path / "home", tmp_path / "ws"
    with FakeModelServer(lambda _i, _b: {"hang": True}) as srv:
        register_model(home, ws, srv.url)
        assert worker_daemon.start_worker(home)["ok"]
        try:
            task_id = _enqueue_queued(home, ws)
            wait_for(lambda: task_status(home, task_id) == "running", timeout=20)
            wait_for(lambda: srv.count >= 1, timeout=20)
            res = RillService(home=home).stop_task(task_id, reason="user_requested")
            assert res["stop_requested"] is True
            srv.release()
            wait_for(lambda: task_status(home, task_id) == "stopped", timeout=30,
                     message=f"status={task_status(home, task_id)}")
            count_at_stop = srv.count
            # Graceful restart of the resident worker must not resurrect a user-stopped task.
            assert worker_daemon.stop_worker(home, timeout_s=10)["ok"]
            assert worker_daemon.start_worker(home)["ok"]
            time.sleep(1.5)
            assert task_status(home, task_id) == "stopped"
            assert srv.count == count_at_stop
            snap = RillService(home=home).get_snapshot(task_id)
            assert snap["recovery"]["category"] == "user_stopped"
            assert snap["recovery"]["auto_retry"] is False
        finally:
            srv.release()
            worker_daemon.stop_worker(home, timeout_s=10)
    assert srv.count == count_at_stop


def test_waiting_approval_and_completed_are_untouched_by_restart(tmp_path: Path) -> None:
    """T08 + T13: waiting-for-approval persists across restart; completed is never re-executed."""
    home, ws = tmp_path / "home", tmp_path / "ws"
    with FakeModelServer(lambda _i, _b: {"content": "[CAMPAIGN_COMPLETE]"}) as srv:
        register_model(home, ws, srv.url)
        assert worker_daemon.start_worker(home)["ok"]
        try:
            task_id = _enqueue_queued(home, ws)
            wait_for(lambda: task_status(home, task_id) == "waiting_approval", timeout=40,
                     message=f"status={task_status(home, task_id)}")
            assert srv.count == 1
            assert worker_daemon.stop_worker(home, timeout_s=10)["ok"]
            assert worker_daemon.start_worker(home)["ok"]
            time.sleep(1.5)
            assert task_status(home, task_id) == "waiting_approval"
            assert srv.count == 1
            svc = RillService(home=home)
            assert svc.get_snapshot(task_id)["recovery"]["category"] == "waiting_approval"
            assert svc.accept_delivery(task_id)["status"] == "completed"
            assert worker_daemon.stop_worker(home, timeout_s=10)["ok"]
            assert worker_daemon.start_worker(home)["ok"]
            time.sleep(1.5)
            assert task_status(home, task_id) == "completed"
            assert srv.count == 1
            assert svc.get_snapshot(task_id)["recovery"]["category"] == "completed"
            with pytest.raises(ValueError):
                AutomationQueue(svc).resume(task_id)
        finally:
            worker_daemon.stop_worker(home, timeout_s=10)
    assert srv.count == 1


def test_model_provider_failures_retry_bounded_then_stop(tmp_path: Path) -> None:
    """T06: persistent provider failure is retried a bounded number of times, then stops."""
    home, ws = tmp_path / "home", tmp_path / "ws"
    with FakeModelServer(lambda _i, _b: {"status": 503, "error": "service unavailable"}) as srv:
        register_model(home, ws, srv.url)
        assert worker_daemon.start_worker(home)["ok"]
        try:
            task_id = _enqueue_queued(home, ws, max_waves=2)
            wait_for(lambda: task_status(home, task_id) == "failed", timeout=90,
                     message=f"status={task_status(home, task_id)}")
            first_count = srv.count
            assert 1 < first_count <= 12, f"retries must be bounded, got {first_count} requests"
            time.sleep(2.0)
            assert srv.count == first_count, "failed task must not be auto-retried after starting"
            assert task_status(home, task_id) == "failed"
            view = RillService(home=home).get_snapshot(task_id)["recovery"]
            assert view["category"] == "provider_unavailable"
            assert view["auto_retry"] is False
        finally:
            worker_daemon.stop_worker(home, timeout_s=10)


def test_model_auth_failure_stops_quickly_with_clear_message(tmp_path: Path) -> None:
    """T06 (auth): invalid credentials are not retried indefinitely and say why."""
    home, ws = tmp_path / "home", tmp_path / "ws"
    with FakeModelServer(lambda _i, _b: {"status": 401, "error": "Incorrect API key provided (invalid api key)"}) as srv:
        register_model(home, ws, srv.url)
        assert worker_daemon.start_worker(home)["ok"]
        try:
            task_id = _enqueue_queued(home, ws, max_waves=2)
            wait_for(lambda: task_status(home, task_id) == "failed", timeout=60,
                     message=f"status={task_status(home, task_id)}")
            assert srv.count == 2, f"auth failure must not retry, got {srv.count} requests"
            view = RillService(home=home).get_snapshot(task_id)["recovery"]
            assert view["category"] == "auth_failed"
            assert "认证失败" in view["label"]
            assert view["auto_retry"] is False
        finally:
            worker_daemon.stop_worker(home, timeout_s=10)


def test_goal_revision_mid_task_is_used_by_next_wave(tmp_path: Path) -> None:
    """T12: a long task picks up the latest goal version on the next cycle."""
    home, ws = tmp_path / "home", tmp_path / "ws"
    holder: dict[str, str] = {}
    revised = {"done": False}

    def handler(idx: int, body: dict) -> dict:
        if idx == 1:
            svc = RillService(home=home)
            svc.revise_goal(holder["task_id"], objective="REVISED OBJECTIVE: analyze module B only", note="mid-run")
            revised["done"] = True
            return {"content": "Wave 1 handoff: initial survey done."}
        return {"content": "[CAMPAIGN_COMPLETE]"}

    with FakeModelServer(handler) as srv:
        register_model(home, ws, srv.url)
        assert worker_daemon.start_worker(home)["ok"]
        try:
            task_id = _enqueue_queued(home, ws, task="ORIGINAL OBJECTIVE: analyze the whole repo", max_waves=3)
            holder["task_id"] = task_id
            wait_for(lambda: task_status(home, task_id) == "waiting_approval", timeout=60,
                     message=f"status={task_status(home, task_id)}")
            assert revised["done"] is True and srv.count >= 2
            second_prompt = json.dumps(srv.requests[1]["body"], ensure_ascii=False)
            assert "REVISED OBJECTIVE" in second_prompt
            snap = RillService(home=home).get_snapshot(task_id)
            assert int((snap.get("goal_summary") or {}).get("version") or 0) >= 2
        finally:
            worker_daemon.stop_worker(home, timeout_s=10)


def test_uncertain_external_side_effect_is_not_auto_replayed(tmp_path: Path) -> None:
    """T19: after an external side effect and a crash, the task pauses instead of re-running."""
    home, ws = tmp_path / "home", tmp_path / "ws"

    def handler(idx: int, _body: dict) -> dict:
        if idx == 1:
            return {"tool_calls": [{"name": "bash", "arguments": {
                "command": "python -c \"open('side_effect.txt','a').write('ran\\n')\""}}]}
        return {"hang": True}

    with FakeModelServer(handler) as srv:
        register_model(home, ws, srv.url)
        assert worker_daemon.start_worker(home)["ok"]
        try:
            task_id = _enqueue_queued(home, ws, max_waves=2)
            side_effect = ws / "side_effect.txt"
            wait_for(lambda: side_effect.is_file() and "ran" in side_effect.read_text(encoding="utf-8"),
                     timeout=30, message="side effect was not performed")
            wait_for(lambda: srv.count >= 2, timeout=20)
            claim = wait_for(lambda: (_c := _claim(home, task_id)) and _c.get("child_pid") and _c, timeout=10)
            child_pid = int(claim["child_pid"])
            daemon_pid = int(worker_daemon.read_worker_status(home)["pid"])
            worker_daemon.stop_worker(home, force=True)
            worker_daemon._terminate_pid(child_pid)
            wait_for(lambda: not is_pid_alive(daemon_pid) and not is_pid_alive(child_pid), timeout=10)
            assert worker_daemon.start_worker(home)["ok"]
            wait_for(lambda: task_status(home, task_id) == "paused", timeout=20)
            time.sleep(1.5)
            assert srv.count == 2, "uncertain action must not be replayed automatically"
            assert side_effect.read_text(encoding="utf-8").count("ran") == 1
            view = RillService(home=home).get_snapshot(task_id)["recovery"]
            assert view["category"] == "worker_interrupted"
            assert view["auto_retry"] is False
        finally:
            srv.release()
            worker_daemon.stop_worker(home, timeout_s=10, force=True)
