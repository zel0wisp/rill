"""Offline end-to-end CLI -> final runtime configuration integration tests.

Covers:
  - Unified default model consistency across `models default`, `doctor`, `run`, and `campaign`
  - Strict rejection of unknown providers (zero silent fallback to DeepSeek)
  - Unified budget inheritance (`RILL_MAX_TOTAL_COST=0.05`) in both `run` and `campaign`
  - Explicit zero-budget semantics (`0.0` preserved, blocks paid spend, allows free models)
  - 4-state pricing (`complete`, `free`, `partial`, `unknown`)
  - Real enforcement of custom model `max_concurrency` in TeamManager and batch sub-agents
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from rill.campaign import CampaignConfig, run_campaign
from rill.cli import main as cli_main
from rill.config.models import ModelRegistry
from rill.core.budget import BudgetLedger
from rill.doctor import run_doctor
from rill.packs.security.subagent import spawn_subagent_batch
from rill.runner import FeatureConfig, RunSpec, _resolve_provider_bundle


def test_default_model_unified_across_models_doctor_run_and_campaign(tmp_path: Path, monkeypatch, capsys) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))
    monkeypatch.delenv("RILL_MODEL", raising=False)

    assert cli_main(["config", "init"]) == 0
    assert cli_main([
        "models", "add", "my-qwen",
        "--model", "qwen3-coder-plus",
        "--api-base", "https://example.invalid/v1",
        "--input-price", "0.50",
        "--output-price", "1.50",
    ]) == 0
    assert cli_main(["models", "default", "my-qwen"]) == 0
    _ = capsys.readouterr()

    # 1. doctor & models list agree on default
    doc = run_doctor(workspace=ws, home=home)
    defaults_in_doctor = [m["alias"] for m in doc["models"] if m["default"]]
    assert defaults_in_doctor == ["my-qwen"]
    assert cli_main(["models", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["default"] == "my-qwen"

    # 2. `rill run` inherits my-qwen into final RunSpec & resolved provider bundle
    captured_run: list[RunSpec] = []

    def fake_run_agent(spec: RunSpec) -> dict:
        captured_run.append(spec)
        return {"status": "done", "exit_code": 0, "reply": "ok"}

    monkeypatch.setattr("rill.cli.run_agent", fake_run_agent)
    assert cli_main(["run", "--workdir", str(ws), "--task", "Check files"]) == 0
    assert len(captured_run) == 1
    assert captured_run[0].provider_preset == "my-qwen"
    rp = _resolve_provider_bundle(captured_run[0])
    assert rp.alias == "my-qwen" and rp.model == "qwen3-coder-plus" and rp.api_base == "https://example.invalid/v1"

    # 3. `rill campaign` inherits the exact same default model
    captured_camp: list[CampaignConfig] = []

    def fake_run_campaign(cfg: CampaignConfig) -> dict:
        captured_camp.append(cfg)
        return {"status": "completed_by_model", "waves_run": 1}

    monkeypatch.setattr("rill.cli.run_campaign", fake_run_campaign)
    assert cli_main(["campaign", "--workdir", str(ws), "--out-dir", str(tmp_path / "camp"), "--task", "Audit"]) == 0
    assert len(captured_camp) == 1
    assert captured_camp[0].provider_preset == "my-qwen"

    # 4. RILL_MODEL env overrides user default consistently everywhere
    monkeypatch.setenv("RILL_MODEL", "glm")
    doc_env = run_doctor(workspace=ws, home=home)
    assert [m["alias"] for m in doc_env["models"] if m["default"]] == ["glm"]
    assert cli_main(["run", "--workdir", str(ws), "--task", "Env override"]) == 0
    assert captured_run[-1].provider_preset == "glm"
    assert cli_main(["campaign", "--workdir", str(ws), "--out-dir", str(tmp_path / "camp2"), "--task", "Env override"]) == 0
    assert captured_camp[-1].provider_preset == "glm"


def test_unknown_provider_never_falls_back_to_deepseek(tmp_path: Path, monkeypatch, capsys) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))

    spec = RunSpec(task="hello", workdir=ws, provider_preset="nonexistent-provider")
    with pytest.raises(ValueError, match="Unknown model or provider"):
        _resolve_provider_bundle(spec)

    # CLI exits cleanly with code 2 and stderr error instead of running DeepSeek
    rc = cli_main(["run", "--workdir", str(ws), "--provider", "nonexistent-provider", "--task", "hello"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "Unknown model or provider" in err


def test_unified_budget_and_zero_budget_semantics_for_run_and_campaign(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))

    captured_run: list[RunSpec] = []
    captured_camp: list[CampaignConfig] = []
    monkeypatch.setattr("rill.cli.run_agent", lambda spec: (captured_run.append(spec), {"status": "done", "exit_code": 0})[1])
    monkeypatch.setattr("rill.cli.run_campaign", lambda cfg: (captured_camp.append(cfg), {"status": "completed_by_model"})[1])

    # 1. RILL_MAX_TOTAL_COST=0.05 applies to BOTH run and campaign
    monkeypatch.setenv("RILL_MAX_TOTAL_COST", "0.05")
    assert cli_main(["run", "--workdir", str(ws), "--task", "t1"]) == 0
    assert cli_main(["campaign", "--workdir", str(ws), "--out-dir", str(tmp_path / "c1"), "--task", "t1"]) == 0
    assert captured_run[-1].max_cost_usd == pytest.approx(0.05)
    assert captured_run[-1].features.max_total_cost_usd == pytest.approx(0.05)
    assert captured_camp[-1].max_total_cost_usd == pytest.approx(0.05)

    # 2. Zero budget via env (RILL_MAX_TOTAL_COST=0) is NEVER silently replaced by 0.40 or 2.50
    monkeypatch.setenv("RILL_MAX_TOTAL_COST", "0")
    assert cli_main(["run", "--workdir", str(ws), "--task", "t2"]) == 0
    assert cli_main(["campaign", "--workdir", str(ws), "--out-dir", str(tmp_path / "c2"), "--task", "t2"]) == 0
    assert captured_run[-1].max_cost_usd == 0.0
    assert captured_camp[-1].max_total_cost_usd == 0.0

    # 3. Zero budget in BudgetLedger allows $0.00 (free model) and blocks any positive spend
    ledger = BudgetLedger(tmp_path / "zero_budget.json", max_total_cost_usd=0.0, hard_limit=True)
    assert ledger.is_exhausted() is False
    free_resv = ledger.reserve("parent", estimated_usd=0.0, actor="free-local")
    assert free_resv.ok is True
    ledger.settle("parent", actual_usd=0.0, cost_known=True, reservation_id=free_resv.reservation_id)
    assert ledger.is_exhausted() is False

    paid_resv = ledger.reserve("parent", estimated_usd=0.001, actor="paid-model")
    assert paid_resv.ok is False

    # 4. Campaign wave runner passes exact max_cost_usd=0.0 (never bumps to 0.05)
    wave_specs: list[RunSpec] = []

    def fake_wave_run(spec: RunSpec) -> dict:
        wave_specs.append(spec)
        return {"status": "done", "elapsed_s": 0.5, "turns": 1, "tool_calls": 0, "cost_usd": 0.0, "cost_known": True, "reply": "ok\n[CAMPAIGN_COMPLETE]"}

    monkeypatch.setattr("rill.campaign.run_agent", fake_wave_run)
    res = run_campaign(CampaignConfig(
        task="Free local audit",
        workdir=ws,
        campaign_dir=tmp_path / "zero_camp",
        sandbox="local",
        max_total_cost_usd=0.0,
    ))
    assert res["status"] == "completed_by_model"
    assert wave_specs[0].max_cost_usd == 0.0


def test_four_state_pricing_prevents_cost_underestimation(tmp_path: Path, monkeypatch, capsys) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))
    reg = ModelRegistry(home=home, workspace=ws)

    # 1. CLI rejects partial pricing (only --input-price without --output-price)
    rc_partial = cli_main([
        "models", "add", "bad-partial",
        "--model", "m1",
        "--api-base", "https://example.invalid/v1",
        "--input-price", "0.50",
    ])
    assert rc_partial == 2
    assert "Partial pricing" in capsys.readouterr().err

    # 2. Free model explicitly marked --free -> $0/token, cost_known=True
    assert cli_main([
        "models", "add", "local-free",
        "--model", "llama3.3",
        "--api-base", "http://127.0.0.1:11434/v1",
        "--free",
    ]) == 0
    _ = capsys.readouterr()
    p_free = reg.get("local-free")
    assert p_free is not None
    assert p_free.pricing_status == "free"
    assert p_free.pricing_per_token() == {"input": 0.0, "cached_input": 0.0, "output": 0.0}

    # 3. Unknown pricing -> returns None (cost_known=False)
    reg.add_model(alias="unpriced", model="custom-x", api_base="https://example.invalid/v1")
    p_unk = reg.get("unpriced")
    assert p_unk is not None and p_unk.pricing_status == "unknown" and p_unk.pricing_per_token() is None

    # 4. Hand-edited partial pricing in models.json -> status='partial', pricing_per_token() is None (never $0 output!)
    reg.add_model(
        alias="hand-partial",
        model="custom-y",
        api_base="https://example.invalid/v1",
        pricing_per_1m={"input": 0.50},
    )
    p_part = reg.get("hand-partial")
    assert p_part is not None and p_part.pricing_status == "partial" and p_part.pricing_per_token() is None

    # 5. Complete pricing -> status='complete', cached defaults conservatively to input rate
    reg.add_model(
        alias="full-priced",
        model="custom-z",
        api_base="https://example.invalid/v1",
        pricing_per_1m={"input": 1.0, "output": 3.0},
    )
    p_full = reg.get("full-priced")
    assert p_full is not None and p_full.pricing_status == "complete"
    rates = p_full.pricing_per_token()
    assert rates is not None and rates["cached_input"] == rates["input"]


def test_custom_model_max_concurrency_is_enforced(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))

    reg = ModelRegistry(home=home, workspace=ws)
    reg.add_model(
        alias="serial-llm",
        model="serial-model-1",
        api_base="http://127.0.0.1:11434/v1",
        free=True,
        max_concurrency=1,
    )

    # 1. ResolvedProvider carries max_concurrency=1
    spec = RunSpec(
        task="test",
        workdir=ws,
        provider_preset="serial-llm",
        features=FeatureConfig(max_subagent_concurrency=4),
    )
    rp = _resolve_provider_bundle(spec)
    assert rp.max_concurrency == 1

    # 2. spawn_subagent_batch serializes execution when custom model has max_concurrency=1
    import threading
    active = 0
    peak_active = 0
    lock = threading.Lock()

    def fake_spawn_task(**kwargs):
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
        import time
        time.sleep(0.03)
        with lock:
            active -= 1
        return {"status": "done", "shard_id": kwargs.get("shard_id")}

    monkeypatch.setattr("rill.packs.security.subagent.spawn_subagent_task", fake_spawn_task)
    out = spawn_subagent_batch(
        [{"goal": "g1", "shard_id": "S1"}, {"goal": "g2", "shard_id": "S2"}, {"goal": "g3", "shard_id": "S3"}],
        workdir=ws,
        parent_session_dir=tmp_path / "sess",
        provider_preset="serial-llm",
        max_concurrency=3,
    )
    assert len(out) == 3
    assert peak_active == 1
