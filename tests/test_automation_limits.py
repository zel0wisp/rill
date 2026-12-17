"""Independent automation limits, including Workbench and durable worker requests."""
import itertools
import json
from pathlib import Path

import pytest

from _offline_model import FakeModelServer, register_model
from rill.service import RillService, TaskRequest
from rill.service.worker import AutomationQueue
from rill.service.worker_config import load_worker_config, save_worker_config


def _task(tmp_path: Path, **options):
    return TaskRequest(task="Prepare report", workdir=tmp_path, kind="campaign", profile="neutral",
                       interaction_mode="autonomous", sandbox="local", provider="offline", **options)


@pytest.mark.parametrize("wall,waves,turns,cost", list(itertools.product(
    [300, "unlimited"], [3, "unlimited"], [7, None], [0.4, "unlimited"],
)))
def test_independent_limits_survive_queue_reload(tmp_path, wall, waves, turns, cost):
    home = tmp_path / "home"
    register_model(home, tmp_path, "http://127.0.0.1:1/v1")
    queue = AutomationQueue(RillService(home=home))
    result = queue.enqueue(_task(tmp_path, max_wall_s=wall, max_waves=waves, wave_max_turns=turns,
                                 max_total_cost=cost), defer=True)
    reloaded = AutomationQueue(RillService(home=home))
    cfg = reloaded._plan(result["task_id"]).exec_cfg
    record = reloaded._state(result["task_id"]).load()
    assert record.summary["automation_limits"] == {
        "max_wall_s": cfg.max_total_wall_s, "max_waves": cfg.max_waves, "wave_max_turns": turns,
    }
    assert record.max_cost_usd == cfg.max_total_cost_usd
    assert (cfg.max_total_wall_s, cfg.max_waves, cfg.wave_max_turns, cfg.max_total_cost_usd) == tuple(
        None if x == "unlimited" else x for x in (wall, waves, turns, cost)
    )


def test_defaults_and_free_only_are_distinct(tmp_path, monkeypatch):
    monkeypatch.delenv("RILL_MAX_TOTAL_COST", raising=False)
    svc = RillService(home=tmp_path / "home")
    cfg = svc._prepare_task_plan(_task(tmp_path)).exec_cfg
    assert (cfg.max_total_wall_s, cfg.max_waves, cfg.max_total_cost_usd) == (18000, 24, 2.50)
    assert svc._prepare_task_plan(_task(tmp_path, max_total_cost=0)).exec_cfg.max_total_cost_usd == 0
    for invalid in ({"max_waves": 0}, {"max_wall_s": 0}, {"max_total_cost": -1}, {"wave_max_turns": 0}):
        with pytest.raises(ValueError):
            svc._prepare_task_plan(_task(tmp_path, **invalid))
    with pytest.raises(ValueError):
        svc._prepare_task_plan(TaskRequest(task="chat", workdir=tmp_path, max_total_cost="unlimited"))


def test_resume_beyond_defaults_and_finish_with_review(tmp_path, monkeypatch):
    home = tmp_path / "home"
    register_model(home, tmp_path, "http://127.0.0.1:1/v1")
    queue = AutomationQueue(RillService(home=home))
    tid = queue.enqueue(_task(tmp_path, max_total_cost="unlimited", max_wall_s="unlimited",
                              max_waves="unlimited"), defer=True)["task_id"]
    plan = queue._plan(tid)
    (plan.meta_dir / "campaign_state.json").write_text(json.dumps({
        "waves": [{"wave": n} for n in range(1, 26)], "elapsed_total_s": 20000, "total_parent_cost": 3.0,
    }), encoding="utf-8")
    queue._transition(tid, "pending", "paused", "Waiting for user")
    monkeypatch.setattr(queue, "worker_online", lambda: True)
    queue.resume(tid)
    calls = []

    def finish(spec):
        calls.append(spec)
        return {"status": "done", "reply": "[CAMPAIGN_COMPLETE]"}

    monkeypatch.setattr("rill.campaign.run_agent", finish)
    queue.run(tid)
    assert queue._state(tid).load().status == "waiting_approval"
    assert len(calls) == 1 and "Work cycle 26." in calls[0].task
    assert calls[0].max_cost_usd is calls[0].max_turns is None
    assert calls[0].features.max_total_cost_usd is None


def test_unlimited_does_not_override_global_budget(tmp_path):
    home = tmp_path / "home"
    settings = load_worker_config(home)
    settings["budget"]["daily_limit_usd"] = 0
    save_worker_config(home, settings)
    with FakeModelServer(lambda i, body: {"content": "[CAMPAIGN_COMPLETE]"}) as server:
        register_model(home, tmp_path, server.url, free=False)
        svc = RillService(home=home)
        result = svc.run_task(_task(tmp_path, max_total_cost="unlimited", max_waves="unlimited"))
        assert result["lifecycle_status"] != "completed"
        assert result["status"] == "completed_cost_budget"
        assert result["waves_run"] == 1
        assert server.count == 0


def test_workbench_unlimited_round_trip(tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("uvicorn")
    import requests
    from test_workbench_backend import _live_workbench_server
    from rill.workbench.app import create_workbench_app

    home = tmp_path / "home"
    with FakeModelServer(lambda i, body: {"content": "[CAMPAIGN_COMPLETE]"}) as server:
        register_model(home, tmp_path, server.url)
        svc = RillService(home=home)
        with _live_workbench_server(create_workbench_app(service=svc)) as base:
            res = requests.post(base + "/api/v1/tasks", json={
                "task": "Prepare a report", "workdir": str(tmp_path), "profile": "neutral",
                "kind": "campaign", "interaction_mode": "autonomous", "provider": "offline", "sandbox": "local",
                "max_total_cost": "unlimited", "max_waves": "unlimited", "max_wall_s": "unlimited",
                "wave_max_turns": None, "max_turns": None,
            }, timeout=10)
            assert res.status_code == 201, res.text
            record = svc.wait_task(res.json()["task_id"], timeout_s=40)
            assert record.status == "waiting_approval", record.status_reason
            assert record.summary["automation_limits"] == {
                "max_wall_s": None, "max_waves": None, "wave_max_turns": None,
            }
            assert record.max_cost_usd is None
            assert server.count == 1
