"""Host-side budget admission for offline Docker waves (no Docker daemon required)."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest

from rill import runner
from rill.core.budget import GlobalBudgetLedger
from rill.service.worker_config import load_worker_config, save_worker_config


def _spec(tmp_path, *, daily=0.6, monthly=0.5):
    home = tmp_path / "home"
    cfg = load_worker_config(home)
    cfg["budget"].update(daily_limit_usd=daily, monthly_limit_usd=monthly)
    save_worker_config(home, cfg)
    return runner.RunSpec(
        task="Report", sandbox="docker", workdir=tmp_path, config_home=home,
        model="test", api_base="https://example.invalid/v1", task_id="first",
        pricing_per_token={"input": 1e-6, "output": 1e-6},
    )


def test_simultaneous_docker_waves_cannot_spend_the_same_balance(tmp_path, monkeypatch):
    spec = _spec(tmp_path)
    started, finish = Event(), Event()
    ledger = GlobalBudgetLedger.from_home(spec.config_home, task_id="observer")

    def docker(request, *, provider):
        assert provider.pricing_status == "complete"
        assert request.task_id == "first"
        assert request.max_cost_usd == 0.5
        started.set()
        assert finish.wait(10)
        return {"status": "done", "cost_usd": 0.30}

    monkeypatch.setattr(runner, "_run_docker", docker)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(runner.run_agent, spec)
        try:
            assert started.wait(10)
            assert ledger.summary()["day"]["reserved_usd"] == 0.5
            blocked = runner.run_agent(replace(spec, task_id="second"))
            assert blocked["stop_reason"] == "budget_exhausted"
            assert blocked["sandbox"].startswith("docker:")
        finally:
            finish.set()
        assert first.result()["global_budget"]["month"]["settled_usd"] == 0.30
    assert ledger.summary()["day"]["reserved_usd"] == 0
    assert spec.max_cost_usd is None


def test_docker_respects_task_cap_and_releases_failed_start(tmp_path, monkeypatch):
    spec = replace(_spec(tmp_path), max_cost_usd=0.1)
    ledger = GlobalBudgetLedger.from_home(spec.config_home, task_id="observer")

    def fail(request, **kwargs):
        assert ledger.summary()["month"]["reserved_usd"] == request.max_cost_usd == 0.1
        raise OSError("Docker unavailable")

    monkeypatch.setattr(runner, "_run_docker", fail)
    with pytest.raises(OSError, match="Docker unavailable"):
        runner.run_agent(spec)
    assert ledger.summary()["month"]["committed_usd"] == 0


def test_docker_unknown_rates_blocked_but_free_model_can_run_at_zero(tmp_path, monkeypatch):
    spec = _spec(tmp_path)
    monkeypatch.setattr(runner, "_run_docker", lambda _, **kw: pytest.fail("unpriced wave started"))
    blocked = runner.run_agent(replace(spec, pricing_per_token={"input": 0}))
    assert "unknown_pricing" in blocked["reply"]
    free = replace(_spec(tmp_path, daily=0), pricing_per_token={"input": 0, "output": 0})
    monkeypatch.setattr(runner, "_run_docker", lambda _, **kw: {"status": "done", "cost_usd": 0})
    assert runner.run_agent(free)["status"] == "done"
