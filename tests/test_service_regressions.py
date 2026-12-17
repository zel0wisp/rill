"""Dedicated regression tests for PR #2 independent review findings (P0 #1-#4, P1 #5-#6).

Covers:
  1. Cross-process `rill tasks stop` cancellation request & live executor acknowledgement
  2. Terminal status classification (limits, budgets, watchdog aborts never mapped to `completed`)
  3. Multi-instance & cross-process `EventBus` monotonic `seq`, live pub/sub, and reconnect replay
  4. Consecutive default Campaign isolation & explicit `--out-dir` collision / `--resume` identity
  5. Goal approve / reject / manual revise synchronizing task objective, summary, and lifecycle status
  6. Async `start_task()` validation failure leaving zero ghost `pending` tasks or `_active` handles
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from rill.cli import main as cli_main
from rill.config.models import ModelRegistry
from rill.core.events import EventBus, read_events_jsonl
from rill.core.goal import GoalStore
from rill.core.lifecycle import (
    InvalidTransitionError,
    cancel_request_path_for,
    read_cancel_request,
)
from rill.service import RillService, TaskRequest


def _register_offline_free(home: Path, ws: Path, alias: str = "offline-free") -> None:
    ModelRegistry(home=home, workspace=ws).add_model(
        alias=alias,
        model="demo-local",
        api_base="http://127.0.0.1:11434/v1",
        free=True,
        set_as_default=True,
    )


# ---------------------------------------------------------------------------
# P0 #1: Cross-process `rill tasks stop` -> cancel_request.json -> executor ack
# ---------------------------------------------------------------------------


def test_cross_process_stop_signals_running_executor_and_requires_ack(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "repo"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))
    _register_offline_free(home, ws)

    started = threading.Event()
    cancel_cb_fired = threading.Event()
    allow_exit = threading.Event()

    def slow_run(spec):
        if spec.on_runtime_ready:
            spec.on_runtime_ready({"cancel_cb": cancel_cb_fired.set, "team_manager": None})
        started.set()
        # Wait until cross-process cancel reaches us, then pause briefly so we can observe pre-ack state
        assert cancel_cb_fired.wait(timeout=5.0), "executor never received cross-process cancel callback"
        allow_exit.wait(timeout=5.0)
        return {"status": "cancelled", "exit_code": 130, "turns": 1, "cost_usd": 0.0, "cost_known": True, "reply": ""}

    svc_owner = RillService(home=home, run_executor=slow_run)
    info = svc_owner.start_task(TaskRequest(
        task="Long audit",
        workdir=ws,
        profile="neutral",
        provider="offline-free",
        max_total_cost=0.0,
    ))
    tid = info["task_id"]
    assert started.wait(timeout=3.0)

    # Invoke `rill tasks stop` in a REAL separate OS subprocess!
    env = dict(os.environ)
    env["RILL_HOME"] = str(home)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    proc = subprocess.run(
        [sys.executable, "-m", "rill", "tasks", "stop", tid, "--reason", "subproc_stop"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    stop_out = json.loads(proc.stdout)
    assert stop_out["ok"] is True
    assert stop_out["stop_requested"] is True
    assert stop_out["live_cancelled"] is False
    # Must NOT falsely claim stopped before executor acknowledges
    assert stop_out["acknowledged"] is False
    assert stop_out["status"] == "running"

    # Executor receives cancel signal via watcher thread
    assert cancel_cb_fired.wait(timeout=3.0)

    # Before executor exits, cancel_request.json exists and is unacknowledged
    entry = svc_owner.store.get_entry(tid)
    assert entry is not None
    cpath = cancel_request_path_for(Path(entry["state_path"]))
    pre_ack = read_cancel_request(cpath)
    assert pre_ack is not None and pre_ack["reason"] == "subproc_stop" and pre_ack["acknowledged_at"] is None

    # Allow executor to finish and confirm cancellation
    allow_exit.set()
    final_rec = svc_owner.wait_task(tid, timeout_s=5.0)
    assert final_rec is not None
    assert final_rec.status == "stopped"
    assert final_rec.status_reason == "subproc_stop"
    assert final_rec.summary.get("cancel_acknowledged") is True
    assert final_rec.summary.get("cancel_acknowledged_at") is not None

    post_ack = read_cancel_request(cpath)
    assert post_ack is not None and post_ack["acknowledged_at"] is not None
    assert str(post_ack["acknowledged_by"]).startswith("executor:")

    events = svc_owner.store.get_events(tid)
    ev_types = [e.type for e in events]
    assert "task.stop_requested" in ev_types
    assert "task.stopped" in ev_types
    assert ev_types.index("task.stop_requested") < ev_types.index("task.stopped")
    # Strict monotonic seq even across OS processes
    seqs = [e.seq for e in events]
    assert seqs == list(range(1, len(events) + 1))


def test_stop_completed_task_is_rejected(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "repo"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))

    svc = RillService(home=home, run_executor=lambda spec: {"status": "done", "exit_code": 0, "reply": "ok"})
    res = svc.run_task(TaskRequest(task="Quick check", workdir=ws, profile="neutral", provider="deepseek"))
    with pytest.raises(InvalidTransitionError):
        svc.stop_task(res["task_id"])


# ---------------------------------------------------------------------------
# P0 #2: Budget/turn/wall/watchdog termination statuses never map to `completed`
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_status", "expected_lifecycle", "expected_event"),
    [
        ("stopped_max_cost", "stopped", "task.stopped"),
        ("stopped_max_turns", "stopped", "task.stopped"),
        ("stopped_max_wall", "stopped", "task.stopped"),
        ("completed_budget", "stopped", "task.stopped"),
        ("completed_cost_budget", "stopped", "task.stopped"),
        ("completed_wall_budget", "stopped", "task.stopped"),
        ("stopped_stuck_loop", "failed", "task.failed"),
        ("watchdog_tripped", "failed", "task.failed"),
        ("aborted_watchdog_loop", "failed", "task.failed"),
        ("aborted_watchdog_no_progress", "failed", "task.failed"),
        ("stopped_usage_limit", "failed", "task.failed"),
        ("stopped_refusal", "failed", "task.failed"),
        ("unknown_weird_exit", "failed", "task.failed"),
        ("done", "completed", "task.completed"),
        ("completed_by_model", "completed", "task.completed"),
    ],
)
def test_terminal_status_mapping_never_misclassifies_limits_or_watchdog(
    tmp_path: Path,
    monkeypatch,
    raw_status: str,
    expected_lifecycle: str,
    expected_event: str,
) -> None:
    home = tmp_path / f"home_{raw_status}"
    ws = tmp_path / "repo"
    ws.mkdir(exist_ok=True)
    monkeypatch.setenv("RILL_HOME", str(home))

    svc = RillService(
        home=home,
        run_executor=lambda spec: {"status": raw_status, "stop_reason": raw_status, "exit_code": 0, "reply": ""},
    )
    res = svc.run_task(TaskRequest(task=f"test {raw_status}", workdir=ws, profile="neutral", provider="deepseek"))
    assert res["lifecycle_status"] == expected_lifecycle
    rec = svc.store.get_record(res["task_id"])
    assert rec is not None and rec.status == expected_lifecycle
    ev_types = [e.type for e in svc.store.get_events(res["task_id"])]
    assert expected_event in ev_types
    if expected_lifecycle != "completed":
        assert "task.completed" not in ev_types


# ---------------------------------------------------------------------------
# P0 #3: Multiple EventBus instances & cross-process seq / pubsub / replay
# ---------------------------------------------------------------------------


def test_multiple_event_bus_instances_unique_seq_live_pubsub_and_replay(tmp_path: Path) -> None:
    ev_path = tmp_path / "events.jsonl"
    bus_a = EventBus(ev_path, task_id="run-shared")
    bus_b = EventBus(ev_path, task_id="run-shared")

    live_a: list[int] = []
    live_b: list[int] = []
    bus_a.subscribe(lambda ev: live_a.append(ev.seq))
    bus_b.subscribe(lambda ev: live_b.append(ev.seq))

    # Concurrent interleaved emits across multiple distinct EventBus instances
    def _worker(worker_idx: int) -> None:
        local_bus = EventBus(ev_path, task_id="run-shared")
        for step in range(5):
            local_bus.emit("turn.started", actor=f"w{worker_idx}", payload={"step": step})

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    persisted = read_events_jsonl(ev_path)
    assert len(persisted) == 20
    seqs = [e.seq for e in persisted]
    assert seqs == list(range(1, 21)), f"duplicate or missing seqs: {seqs}"
    assert live_a == seqs
    assert live_b == seqs

    # Simulate disconnect after seq=7 and reconnect replay
    replayed = read_events_jsonl(ev_path, after_seq=7)
    assert [e.seq for e in replayed] == list(range(8, 21))


def test_cross_process_event_bus_monotonic_seq_and_external_sync(tmp_path: Path) -> None:
    ev_path = tmp_path / "cross_events.jsonl"
    bus_main = EventBus(ev_path, task_id="run-xproc")
    seen_live: list[tuple[int, str]] = []
    bus_main.subscribe(lambda ev: seen_live.append((ev.seq, ev.type)))

    e1 = bus_main.emit("task.created", actor="user")
    e2 = bus_main.emit("turn.started", actor="parent", payload={"turn": 1})
    assert (e1.seq, e2.seq) == (1, 2)

    # Spawn a separate OS process that emits 3 events into the same events.jsonl
    src_path = str(Path(__file__).resolve().parent.parent / "src")
    script = (
        "import sys; from pathlib import Path; "
        f"sys.path.insert(0, {src_path!r}); "
        "from rill.core.events import EventBus; "
        f"b = EventBus(Path({str(ev_path)!r}), task_id='run-xproc'); "
        "b.emit('goal.proposal_decided', actor='user', payload={'approved': True}); "
        "b.emit('goal.revised', actor='user', payload={'version': 2}); "
        "b.emit('team.steered', actor='user', payload={'member': 'm1'});"
    )
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=15, check=False)
    assert proc.returncode == 0, proc.stderr

    # Sync external events into live subscribers, then emit another local event
    pulled = bus_main.sync_external()
    assert [e.seq for e in pulled] == [3, 4, 5]
    e6 = bus_main.emit("task.completed", actor="system")
    assert e6.seq == 6

    assert [seq for seq, _ in seen_live] == [1, 2, 3, 4, 5, 6]
    replayed = read_events_jsonl(ev_path, after_seq=2)
    assert [e.seq for e in replayed] == [3, 4, 5, 6]


def test_nested_emit_preserves_order_for_every_subscriber(tmp_path: Path) -> None:
    bus = EventBus(tmp_path / "events.jsonl", task_id="report")
    seen = []

    def on_settlement(event):
        if event.type == "settlement.started":
            bus.emit("task.status_changed", payload={"to": "settling"})

    bus.subscribe(on_settlement)
    bus.subscribe(lambda event: seen.append(event.seq))
    bus.emit("settlement.started")
    assert seen == [e.seq for e in bus.read_since()] == [1, 2]


def test_last_seq_does_not_swallow_external_notifications(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    bus = EventBus(path, task_id="report")
    seen = []
    bus.subscribe(lambda event: seen.append(event.seq))
    # Append a complete record as an independent writer would.
    event = {"seq": 1, "ts": 1, "type": "goal.revised", "task_id": "report"}
    path.write_text(json.dumps(event) + "\n", encoding="utf-8")
    assert bus.last_seq == 1
    bus.sync_external()
    bus.emit("task.completed")
    assert seen == [1, 2]


@pytest.mark.parametrize("complete", [False, True])
def test_append_recovers_unterminated_tail(tmp_path: Path, complete: bool) -> None:
    path = tmp_path / "events.jsonl"
    event = {"seq": 1, "ts": 1, "type": "task.created", "task_id": "report"}
    line = json.dumps(event)
    path.write_bytes((line if complete else line[:12]).encode())
    bus = EventBus(path, task_id="report")
    appended = bus.emit("task.completed")
    replay = bus.read_since()
    assert appended.seq == (2 if complete else 1)
    assert [e.seq for e in replay] == list(range(1, appended.seq + 1))
    assert replay[-1] == appended


def test_failed_emit_does_not_consume_a_sequence_number(tmp_path: Path) -> None:
    bus = EventBus(tmp_path / "events.jsonl", task_id="report")
    bus.emit("task.created")
    with pytest.raises(TypeError):
        bus.emit("turn.started", payload={"invalid": object()})
    assert bus.emit("task.completed").seq == 2


def test_resume_missing_directory_never_starts_a_new_task(tmp_path: Path) -> None:
    out = tmp_path / "missing"
    svc = RillService(home=tmp_path / "home", campaign_executor=lambda cfg: {"status": "done"})
    req = TaskRequest(task="Report", workdir=tmp_path, profile="neutral",
                      kind="campaign", out_dir=out, resume=True)
    with pytest.raises(ValueError, match="--resume"):
        svc.run_task(req)
    assert not out.exists()
    assert not svc.store.list_tasks()


@pytest.mark.parametrize("contents", ['{"waves":', '{}', '{"waves": "bad"}'])
def test_resume_invalid_checkpoint_leaves_no_task(tmp_path: Path, contents: str) -> None:
    out = tmp_path / "old"
    meta = out / "campaign_meta"
    meta.mkdir(parents=True)
    checkpoint = meta / "campaign_state.json"
    checkpoint.write_text(contents, encoding="utf-8")
    svc = RillService(home=tmp_path / "home", campaign_executor=lambda cfg: pytest.fail("unexpected run"))
    req = TaskRequest(task="Report", workdir=tmp_path, profile="neutral",
                      kind="campaign", out_dir=out, resume=True)
    with pytest.raises(ValueError, match="--resume"):
        svc.run_task(req)
    assert list(meta.iterdir()) == [checkpoint]
    assert not svc.store.list_tasks()


def test_resume_legacy_campaign_without_lifecycle_record(tmp_path: Path) -> None:
    out = tmp_path / "old"
    meta = out / "campaign_meta"
    meta.mkdir(parents=True)
    checkpoint = meta / "campaign_state.json"
    checkpoint.write_text('{"waves": [{"wave": 1}], "next_wave": 2}', encoding="utf-8")
    resumed = []

    def fake_campaign(cfg):
        resumed.append((cfg.resume, Path(cfg.campaign_dir)))
        return {"status": "completed_by_model"}

    svc = RillService(home=tmp_path / "home", campaign_executor=fake_campaign)
    svc.run_task(TaskRequest(task="Report", workdir=tmp_path, profile="neutral",
                             kind="campaign", out_dir=out, resume=True))
    assert resumed == [(True, out.resolve())]
    assert len(svc.store.list_tasks()) == 1


# ---------------------------------------------------------------------------
# P0 #4: Default Campaign isolation & explicit `--out-dir` collision / resume
# ---------------------------------------------------------------------------


def test_consecutive_default_campaigns_isolated_and_duplicate_out_dir_guarded(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "repo"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))

    captured_dirs: list[Path] = []
    call_count = 0

    def fake_campaign(cfg):
        nonlocal call_count
        call_count += 1
        captured_dirs.append(Path(cfg.campaign_dir))
        if call_count == 3:
            # Third call (explicit out-dir) stops due to cost budget so it can be resumed
            return {"status": "completed_cost_budget", "stop_reason": "budget hit", "waves_run": 1, "total_cost_usd": 0.05}
        return {"status": "completed_by_model", "stop_reason": "done", "waves_run": 1, "total_cost_usd": 0.01}

    monkeypatch.setattr("rill.cli.run_campaign", fake_campaign)

    # 1. Two consecutive default `rill campaign` calls without `--out-dir` get distinct isolated dirs & records
    assert cli_main(["campaign", "--workdir", str(ws), "--task", "Campaign Alpha"]) == 0
    out1 = json.loads(capsys.readouterr().out)
    assert cli_main(["campaign", "--workdir", str(ws), "--task", "Campaign Beta"]) == 0
    out2 = json.loads(capsys.readouterr().out)

    assert out1["task_id"] != out2["task_id"]
    assert captured_dirs[0] != captured_dirs[1]
    svc = RillService(home=home)
    rec1 = svc.store.get_record(out1["task_id"])
    rec2 = svc.store.get_record(out2["task_id"])
    assert rec1 is not None and rec2 is not None
    assert rec1.objective == "Campaign Alpha" and rec1.status == "completed"
    assert rec2.objective == "Campaign Beta" and rec2.status == "completed"
    assert rec1.session_dir != rec2.session_dir

    # 2. Explicit `--out-dir` creates task #3 (ends in `stopped` due to budget)
    explicit_dir = tmp_path / "explicit_camp"
    assert cli_main(["campaign", "--workdir", str(ws), "--out-dir", str(explicit_dir), "--task", "Campaign Gamma"]) == 0
    out3 = json.loads(capsys.readouterr().out)
    tid3 = out3["task_id"]
    assert out3["lifecycle_status"] == "stopped"

    # 3. Reusing the same `--out-dir` WITHOUT `--resume` MUST fail cleanly and NOT overwrite or alias task #3
    rc_conflict = cli_main(["campaign", "--workdir", str(ws), "--out-dir", str(explicit_dir), "--task", "Conflicting"])
    err = capsys.readouterr().err
    assert rc_conflict == 2
    assert "already contains task" in err
    assert len(svc.store.list_tasks()) == 3
    assert svc.store.get_record(tid3).objective == "Campaign Gamma"

    # 4. Reusing `--out-dir` WITH `--resume` reuses the exact same task_id and transitions stopped -> running -> completed
    assert cli_main([
        "campaign", "--workdir", str(ws), "--out-dir", str(explicit_dir), "--resume", "--task", "Campaign Gamma"
    ]) == 0
    out4 = json.loads(capsys.readouterr().out)
    assert out4["task_id"] == tid3
    assert out4["lifecycle_status"] == "completed"
    assert len(svc.store.list_tasks()) == 3
    resumed_events = svc.store.get_events(tid3)
    assert [e.seq for e in resumed_events] == list(range(1, len(resumed_events) + 1))


# ---------------------------------------------------------------------------
# P1 #5: Goal approve / reject / manual revise syncs task state & index
# ---------------------------------------------------------------------------


def test_goal_approve_reject_and_manual_revise_sync_task_state_and_index(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "repo"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))

    # --- Case A: Approve proposed_revision ---
    def run_propose(spec):
        gstore = GoalStore(spec.session_dir / "rill_meta" / "goal.json", objective=spec.task)
        gstore.propose_revision(
            rationale="Expand scope to helper.c",
            proposed_objective="Audit parser.c and helper.c",
            proposed_scope=["parser.c", "helper.c"],
        )
        return {"status": "done", "exit_code": 0, "goal_summary": gstore.summary(), "reply": "proposed"}

    svc = RillService(home=home, run_executor=run_propose)
    r_app = svc.run_task(TaskRequest(task="Audit parser.c", workdir=ws, profile="neutral", provider="deepseek"))
    tid_app = r_app["task_id"]
    assert r_app["lifecycle_status"] == "waiting_approval"

    live_evs: list[tuple[int, str]] = []
    sub = svc.subscribe(tid_app, lambda ev: live_evs.append((ev.seq, ev.type)))
    assert sub is not None
    pid = GoalStore(svc.store.resolve_goal_path(tid_app)).load()["proposed_revision"]["proposal_id"]
    app_out = svc.approve_goal_proposal(tid_app, proposal_id=pid, approve=True, note="approved expansion")
    svc.unsubscribe(tid_app, sub)

    assert app_out["task_status"] == "paused"
    assert app_out["objective"] == "Audit parser.c and helper.c"
    rec_app = svc.store.get_record(tid_app)
    assert rec_app is not None
    assert rec_app.status == "paused"
    assert rec_app.objective == "Audit parser.c and helper.c"
    assert rec_app.summary["goal_summary"]["version"] == 2
    assert rec_app.summary["goal_summary"]["status"] == "active"
    listed_app = next(r for r in svc.store.list_tasks() if r["task_id"] == tid_app)
    assert listed_app["status"] == "paused"
    assert listed_app["objective"] == "Audit parser.c and helper.c"
    assert [t for _, t in live_evs] == ["goal.proposal_decided", "goal.revised", "task.status_changed"]

    # --- Case B: Reject proposed_revision ---
    r_rej = svc.run_task(TaskRequest(task="Audit auth.c", workdir=ws, profile="neutral", provider="deepseek"))
    tid_rej = r_rej["task_id"]
    assert r_rej["lifecycle_status"] == "waiting_approval"

    pid = GoalStore(svc.store.resolve_goal_path(tid_rej)).load()["proposed_revision"]["proposal_id"]
    rej_out = svc.approve_goal_proposal(tid_rej, proposal_id=pid, approve=False, note="keep original scope")
    assert rej_out["task_status"] == "paused"
    assert rej_out["objective"] == "Audit auth.c"
    rec_rej = svc.store.get_record(tid_rej)
    assert rec_rej is not None
    assert rec_rej.status == "paused"
    assert rec_rej.objective == "Audit auth.c"
    assert rec_rej.summary["goal_summary"]["status"] == "active"

    # --- Case C: Manual revise unblocks a `blocked` task ---
    def run_blocked(spec):
        gstore = GoalStore(spec.session_dir / "rill_meta" / "goal.json", objective=spec.task)
        gstore.set_blocked("missing test fixture")
        return {"status": "done", "exit_code": 0, "goal_summary": gstore.summary(), "reply": "blocked"}

    svc_blk = RillService(home=home, run_executor=run_blocked)
    r_blk = svc_blk.run_task(TaskRequest(task="Run fixture audit", workdir=ws, profile="neutral", provider="deepseek"))
    tid_blk = r_blk["task_id"]
    assert r_blk["lifecycle_status"] == "blocked"

    rev_out = svc_blk.revise_goal(tid_blk, objective="Use synthetic fixture instead", note="unblocked by user")
    assert rev_out["task_status"] == "paused"
    assert rev_out["objective"] == "Use synthetic fixture instead"
    rec_blk = svc_blk.store.get_record(tid_blk)
    assert rec_blk is not None
    assert rec_blk.status == "paused"
    assert rec_blk.objective == "Use synthetic fixture instead"
    assert rec_blk.summary["goal_summary"]["version"] == 2
    assert rec_blk.summary["goal_summary"]["status"] == "active"


# ---------------------------------------------------------------------------
# P1 #6: Async `start_task()` validation failure leaves zero pending/active residue
# ---------------------------------------------------------------------------


def test_async_start_validation_failure_leaves_no_pending_task_or_active_handle(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "repo"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))

    svc = RillService(home=home, run_executor=lambda spec: {"status": "done"})

    # 1. Unknown provider
    with pytest.raises(ValueError, match="Unknown model or provider"):
        svc.start_task(TaskRequest(task="bad prov", workdir=ws, provider="no-such-provider"))

    # 2. Zero budget with paid model (deepseek)
    with pytest.raises(ValueError, match="Zero budget"):
        svc.start_task(TaskRequest(task="zero budget paid", workdir=ws, provider="deepseek", max_total_cost=0.0))

    # 3. Negative budget
    with pytest.raises(ValueError, match="negative"):
        svc.start_task(TaskRequest(task="neg budget", workdir=ws, provider="deepseek", max_total_cost=-0.5))

    # 4. --resume without out_dir
    with pytest.raises(ValueError, match="--resume"):
        svc.start_task(TaskRequest(task="bad resume", workdir=ws, kind="campaign", resume=True))

    # Assert ZERO active handles, ZERO index entries, and ZERO leftover task_state.json files
    assert svc._active == {}
    assert svc.store.list_tasks() == []
    tasks_root = home / "tasks"
    leftover_states = list(tasks_root.rglob("task_state.json")) if tasks_root.exists() else []
    assert leftover_states == []

@pytest.mark.parametrize("state, waiting", [("blocked", "blocked"), ("needs_clarification", "waiting_approval")])
@pytest.mark.parametrize("approve", [False, True])
def test_decide_legacy_request_while_waiting(tmp_path, state, waiting, approve):
    def run(spec):
        store = GoalStore(spec.session_dir / "rill_meta" / "goal.json", objective=spec.task)
        store.propose_revision(rationale="New format", proposed_objective="Write a memo")
        data = store.load()
        del data["proposed_revision"]["proposal_id"]
        data.update(status=state, status_reason="Need input")
        if state == "needs_clarification":
            data["clarification_questions"] = ["Which format?"]
        store.path.write_text(json.dumps(data), encoding="utf-8")
        return {"status": "done", "reply": "Need input", "goal_summary": store.summary()}

    svc = RillService(home=tmp_path / "home", run_executor=run)
    task = svc.run_task(TaskRequest(task="Write a report", workdir=tmp_path, profile="neutral", provider="deepseek"))
    tid = task["task_id"]
    assert task["lifecycle_status"] == waiting
    goal = GoalStore(svc.store.resolve_goal_path(tid))
    pid = goal.load()["proposed_revision"]["proposal_id"]
    result = svc.approve_goal_proposal(tid, proposal_id=pid, approve=approve, note="Reviewed")
    assert result["task_status"] == ("paused" if approve else waiting)
    assert not result["goal_summary"]["has_pending_proposal"]
    assert svc.store.get_record(tid).status == result["task_status"]
    assert svc.store.get_entry(tid)["status"] == result["task_status"]
    if approve:
        assert result["goal"]["version"] == 2 and result["objective"] == "Write a memo"
    else:
        assert result["goal"]["version"] == 1 and result["objective"] == "Write a report"
        assert result["goal"]["status"] == state and result["goal"]["status_reason"] == "Need input"
        assert result["goal"]["proposed_revision"]["user_note"] == "Reviewed"
        if state == "needs_clarification":
            assert result["goal"]["clarification_questions"] == ["Which format?"]
