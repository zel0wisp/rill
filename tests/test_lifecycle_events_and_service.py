"""Offline tests for TaskLifecycle, EventBus/SSE replay, RillService, Dual-Graph DTO, and `rill tasks` CLI."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from rill.cli import main as cli_main
from rill.core.events import EventBus, read_events_jsonl
from rill.core.goal import GoalCriterion, GoalStore
from rill.core.graph_memory import ExplorationGraphStore
from rill.core.lifecycle import InvalidTransitionError, TaskLifecycleStore, TaskRecord
from rill.service import RillService, TaskRequest


def test_task_lifecycle_valid_and_invalid_transitions(tmp_path: Path) -> None:
    rec = TaskRecord(
        task_id="run-001",
        kind="run",
        title="Audit repo",
        objective="Check memory safety",
        workdir=str(tmp_path),
        session_dir=str(tmp_path / "sess"),
    )
    store = TaskLifecycleStore(tmp_path / "task_state.json", initial=rec)
    assert store.load().status == "pending"

    # Illegal direct jump pending -> completed
    with pytest.raises(InvalidTransitionError):
        store.transition("completed")

    r1, prev1 = store.transition("running", reason="started")
    assert prev1 == "pending" and r1.status == "running" and r1.started_at is not None

    r2, prev2 = store.transition("settling", reason="budget_low")
    assert prev2 == "running" and r2.status == "settling"

    r3, prev3 = store.transition("completed", reason="done", summary_update={"cost_usd": 0.01})
    assert prev3 == "settling" and r3.status == "completed" and r3.ended_at is not None
    assert len(r3.transitions) == 3

    # Completed is strictly terminal
    with pytest.raises(InvalidTransitionError):
        store.transition("running")


def test_event_bus_monotonic_seq_recovery_pubsub_and_sse(tmp_path: Path) -> None:
    ev_path = tmp_path / "events.jsonl"
    bus = EventBus(ev_path, task_id="run-ev1")
    seen: list[int] = []
    sid = bus.subscribe(lambda ev: seen.append(ev.seq))

    e1 = bus.emit("task.created", actor="user", payload={"title": "Demo"})
    e2 = bus.emit("turn.started", actor="parent", payload={"turn": 1})
    bus.unsubscribe(sid)
    e3 = bus.emit("settlement.started", actor="system", payload={"reason": "task_deadline"})

    assert seen == [1, 2]
    assert (e1.seq, e2.seq, e3.seq) == (1, 2, 3)
    sse = e3.to_sse()
    assert sse.startswith("id: 3\nevent: settlement.started\ndata: ")
    assert sse.endswith("\n\n")

    # Re-opening EventBus after restart continues monotonic seq without collision
    bus2 = EventBus(ev_path, task_id="run-ev1")
    e4 = bus2.emit("task.completed", actor="system", payload={"status": "completed"})
    assert e4.seq == 4

    replayed = read_events_jsonl(ev_path, after_seq=2)
    assert [e.seq for e in replayed] == [3, 4]
    filtered = read_events_jsonl(ev_path, event_types=["settlement.started"])
    assert len(filtered) == 1 and filtered[0].seq == 3


def test_service_sync_run_events_goal_approval_steer_and_dual_graph(tmp_path: Path, monkeypatch, capsys) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "repo"
    ws.mkdir()
    src = ws / "parser.c"
    src.write_text("int parse(void) { return 0; }\n", encoding="utf-8")
    mem_path = tmp_path / "memory.json"
    monkeypatch.setenv("RILL_HOME", str(home))

    def fake_run(spec):
        # Populate GoalStore (with pending proposal), ExplorationGraphStore, and emit settlement event
        gpath = spec.session_dir / "rill_meta" / "goal.json"
        gstore = GoalStore(
            gpath,
            objective=spec.task,
            criteria=[GoalCriterion("C1", "report", kind="file_nonempty", path="parser.c")],
        )
        gstore.propose_revision(rationale="include helper.c", proposed_scope=["parser.c", "helper.c"])

        mstore = ExplorationGraphStore(mem_path)
        ev = mstore.record_evidence(kind="file_excerpt", summary="checked parse()", rel_path="parser.c", workspace=ws)
        mstore.add_node(kind="finding", summary="Unchecked length in parse()", scope="parser", evidence_ids=[ev["evidence_id"]])

        if spec.event_bus is not None:
            spec.event_bus.emit("settlement.started", actor="system", payload={"reason": "task_deadline"})
            spec.event_bus.emit("verifier.checked", actor="verifier", payload={"status": "passed"})
        return {
            "status": "done",
            "exit_code": 0,
            "turns": 3,
            "cost_usd": 0.002,
            "cost_known": True,
            "goal_summary": gstore.summary(),
            "reply": "Proposed scope expansion.",
        }

    svc = RillService(home=home, run_executor=fake_run)
    res = svc.run_task(TaskRequest(
        task="Audit parser.c",
        workdir=ws,
        profile="neutral",
        provider="deepseek",
        memory_path=mem_path,
    ))
    task_id = res["task_id"]
    assert res["lifecycle_status"] == "waiting_approval"

    # 1. Inspect via `rill tasks list / show / events / graph`
    assert cli_main(["tasks", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["count"] == 1 and listed["tasks"][0]["task_id"] == task_id

    assert cli_main(["tasks", "events", task_id, "--sse"]) == 0
    sse_out = capsys.readouterr().out
    assert "event: task.created" in sse_out
    assert "event: settlement.started" in sse_out
    assert "event: verifier.checked" in sse_out

    assert cli_main(["tasks", "graph", task_id]) == 0
    graph = json.loads(capsys.readouterr().out)
    assert graph["summary"]["exploration_nodes"] >= 3  # goal + criterion + finding
    assert graph["summary"]["asset_nodes"] >= 1        # parser.c
    assert graph["summary"]["anchors"] >= 1

    # 2. Approve proposed goal revision via CLI `rill tasks goal --approve`
    assert cli_main(["tasks", "goal", task_id]) == 0
    pid = json.loads(capsys.readouterr().out)["goal"]["proposed_revision"]["proposal_id"]
    assert cli_main(["tasks", "goal", task_id, "--approve", "--proposal-id", pid, "--note", "approved scope"]) == 0
    approved = json.loads(capsys.readouterr().out)
    assert approved["approved"] is True
    assert approved["goal"]["version"] == 2
    assert approved["goal"]["scope"] == ["parser.c", "helper.c"]

    # 3. Steer team member via CLI `rill tasks steer`
    assert cli_main(["tasks", "steer", task_id, "parser-auditor", "check bounds on line 10"]) == 0
    steered = json.loads(capsys.readouterr().out)
    assert steered["ok"] is True


def test_service_async_start_and_live_stop(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "repo"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))

    # Register an offline free model so async prevalidation passes cleanly
    from rill.config.models import ModelRegistry
    ModelRegistry(home=home, workspace=ws).add_model(
        alias="offline-free",
        model="demo-local",
        api_base="http://127.0.0.1:11434/v1",
        free=True,
        set_as_default=True,
    )

    started = threading.Event()
    cancelled = threading.Event()

    def slow_run(spec):
        if spec.on_runtime_ready:
            spec.on_runtime_ready({"cancel_cb": cancelled.set, "team_manager": None})
        started.set()
        cancelled.wait(timeout=5.0)
        return {"status": "cancelled", "exit_code": 130, "turns": 1, "cost_usd": 0.0, "cost_known": True, "reply": ""}

    svc = RillService(home=home, run_executor=slow_run)
    info = svc.start_task(TaskRequest(
        task="Long running task",
        workdir=ws,
        profile="neutral",
        provider="offline-free",
        max_total_cost=0.0,
    ))
    tid = info["task_id"]
    assert started.wait(timeout=3.0)

    stop_res = svc.stop_task(tid, reason="user_clicked_stop")
    assert stop_res["ok"] is True and stop_res["live_cancelled"] is True
    assert cancelled.is_set()

    final_rec = svc.wait_task(tid, timeout_s=3.0)
    assert final_rec is not None and final_rec.status == "stopped"
    ev_types = [e.type for e in svc.store.get_events(tid)]
    assert "task.stopped" in ev_types

def test_task_state_retries_sharing_violations_without_swallowing_errors(tmp_path, monkeypatch):
    from rill.core.fs import read_json_retry, read_json_strict

    path = tmp_path / "task_state.json"
    store = TaskLifecycleStore(path)
    with pytest.raises(FileNotFoundError):
        store.load()
    path.write_text("{", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        store.load()

    record = TaskRecord(task_id="run-001", kind="run", title="Report", objective="Write report",
                        workdir=str(tmp_path), session_dir=str(tmp_path))
    path.write_text(json.dumps(record.to_dict()), encoding="utf-8")
    original = Path.read_text
    failures = 2

    def sometimes_busy(file, *args, **kwargs):
        nonlocal failures
        if file == path and failures:
            failures -= 1
            raise PermissionError("state temporarily busy")
        return original(file, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", sometimes_busy)
    assert store.load().task_id == record.task_id
    assert failures == 0
    failures = 2
    with pytest.raises(PermissionError):
        read_json_strict(path, timeout_s=0)
    assert read_json_retry(path, timeout_s=0, default="fallback") == "fallback"
