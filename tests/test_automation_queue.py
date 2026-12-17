"""Worker claims, process recovery and cancellation using only offline fixtures."""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from rill.config.models import ModelRegistry
from rill.core.goal import GoalStore
from rill.service import RillService, TaskRequest
from rill.service.worker import AutomationQueue


def prepare(tmp_path, monkeypatch, execute):
    home = tmp_path / "home"
    ModelRegistry(home=home, workspace=tmp_path).add_model(
        alias="offline", model="demo", api_base="http://127.0.0.1:11434/v1", free=True)
    service = RillService(home=home, campaign_executor=execute)
    queue = AutomationQueue(service)
    launches = []
    monkeypatch.setattr(queue, "_launch", lambda tid: launches.append(tid) or {"task_id": tid})
    req = TaskRequest(task="Write report", workdir=tmp_path, provider="offline", profile="neutral",
                      kind="campaign", interaction_mode="autonomous", sandbox="local", max_total_cost=0)
    task_id = queue.enqueue(req)["task_id"]
    return queue, task_id, launches


def test_recover_requeues_only_pending_and_pauses_interrupted(tmp_path, monkeypatch):
    queue, tid, launches = prepare(tmp_path, monkeypatch, lambda cfg: pytest.fail("unexpected run"))
    assert queue.recover() == [tid] and launches == [tid, tid]
    state = queue._state(tid)
    state.transition("running")
    assert queue.recover() == []
    assert state.load().status == "paused"
    assert queue.recover() == []
    queue.resume(tid)
    assert state.load().status == "pending"
    queue.service.stop_task(tid)
    queue.run(tid)
    assert state.load().status == "stopped"
    assert queue.recover() == []


def test_worker_pause_and_resume_use_one_inbox_and_original_budget(tmp_path, monkeypatch):
    ready = threading.Event()
    calls = []

    def run(cfg):
        calls.append((cfg.task_id, cfg.max_total_cost_usd))
        if len(calls) == 1:
            ready.set()
            assert cfg.cancel_event.wait(6)
            return {"status": "cancelled"}
        goal = GoalStore(cfg.campaign_dir / "campaign_meta" / "goal.json", objective=cfg.task)
        return {"status": "completed_by_model", "goal_summary": goal.summary(),
                "outcome": {"acceptance": {"status": "needs_human"}}}

    queue, tid, launches = prepare(tmp_path, monkeypatch, run)
    thread = threading.Thread(target=queue.run, args=(tid,))
    thread.start()
    try:
        assert ready.wait(5)
        assert queue.recover() == []
        with pytest.raises(TimeoutError):
            queue.run(tid)
        other = RillService(home=queue.service.store.home)
        assert other.pause_task(tid)["stop_requested"]
    finally:
        thread.join(timeout=8)
    assert queue._state(tid).load().status == "paused"
    queue.resume(tid)
    queue.run(tid)
    queue.run(tid)
    assert launches == [tid, tid]
    assert calls == [(tid, 0.0), (tid, 0.0)]
    assert queue._state(tid).load().status == "waiting_approval"
    assert queue.service.accept_delivery(tid)["status"] == "completed"
    with pytest.raises(ValueError):
        queue.resume(tid)


def test_resume_rejects_exhausted_checkpoint(tmp_path, monkeypatch):
    queue, tid, launches = prepare(tmp_path, monkeypatch, lambda cfg: pytest.fail("unexpected run"))
    state = queue._state(tid)
    state.transition("paused")
    checkpoint = Path(state.path).with_name("campaign_state.json")
    checkpoint.write_text(json.dumps({"waves": [{}] * 24}), encoding="utf-8")
    with pytest.raises(ValueError, match="上限"):
        queue.resume(tid)
    assert launches == [tid] and state.load().status == "paused"
