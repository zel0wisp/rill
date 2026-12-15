"""Offline checks at the provider boundary. No external endpoints are used."""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from rill.cli import main
from rill.runner import RunSpec, _resolve_provider_bundle, run_agent
from rill.runtime.agent import Agent


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))
    ws = tmp_path / "reports"
    ws.mkdir()
    # Include hand-edited, incomplete rates as well as normal CLI profiles.
    models = {
        "first": {"model": "report-v1", "pricing_per_1m": {"input": 1, "output": 3}},
        "second": {"model": "report-v1", "pricing_per_1m": {"input": 2, "output": 3}},
        "local": {"model": "offline", "free": True},
        "unknown": {"model": "other"},
        "partial": {"model": "partial-v1", "pricing_per_1m": {"input": 1}},
        "cached": {"model": "cache", "pricing_per_1m": {"input": 0, "output": 0, "cached_input": 1}},
    }
    for alias, profile in models.items():
        profile["api_base"] = f"https://{alias}.invalid/v1"
    (home / "models.json").write_text(json.dumps({"models": models}), encoding="utf-8")
    return ws


def test_provider_selects_endpoint_and_price_even_when_model_id_is_shared(workspace):
    spec = RunSpec(task="Report", workdir=workspace, provider_preset="second", model="report-v1")
    resolved = _resolve_provider_bundle(spec)
    assert resolved.alias == "second"
    assert resolved.api_base == "https://second.invalid/v1"
    assert resolved.pricing["input"] == pytest.approx(2e-6)
    spec.provider_preset = "missing"
    with pytest.raises(ValueError, match="Unknown model or provider"):
        _resolve_provider_bundle(spec)


def test_shared_model_id_requires_an_explicit_provider(workspace, monkeypatch, capsys):
    monkeypatch.setattr(Agent, "run", lambda self: pytest.fail("ambiguous request dispatched"))
    rc = main(["run", "--task", "Report", "--workdir", str(workspace), "--profile", "neutral",
               "--sandbox", "local", "--model", "report-v1"])
    assert rc == 2
    assert "--provider" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["run", "campaign"])
@pytest.mark.parametrize("alias", ["first", "unknown", "partial", "cached", "local"])
def test_zero_budget_checks_the_first_request(workspace: Path, monkeypatch, command, alias):
    # Exercise the actual CLI, resolution, ledger and agent loop up to the transport.
    monkeypatch.setattr(Agent, "credentials", lambda *args: (None, "test"))
    send = Mock(return_value={
        "output": {"role": "assistant", "content": "Report ready.\n[CAMPAIGN_COMPLETE]"},
        "usage": {"input_tokens": 10, "output_tokens": 5},
    })
    monkeypatch.setattr(Agent, "_send_request", send)
    args = [command, "--workdir", str(workspace), "--task", "Summarize a table",
            "--profile", "neutral", "--sandbox", "local", "--model", alias, "--max-total-cost", "0"]
    if command == "campaign":
        args += ["--out-dir", str(workspace.parent / "campaign"), "--max-waves", "1"]
    rc = main(args)
    if alias == "local":
        send.assert_called_once()
        assert rc == 0
    else:
        send.assert_not_called()
        assert rc == 2


def test_zero_budget_does_not_assume_other_models_on_a_free_endpoint_are_free(workspace, monkeypatch):
    monkeypatch.setattr(Agent, "run", lambda self: pytest.fail("unpriced override started"))
    rc = main(["run", "--workdir", str(workspace), "--task", "Report", "--profile", "neutral",
               "--sandbox", "local", "--provider", "local", "--model", "another-id", "--max-total-cost", "0"])
    assert rc == 2


def test_zero_budget_rejects_partial_explicit_rates_before_docker(workspace, monkeypatch):
    monkeypatch.setattr("rill.runner.run_with_tree_timeout", lambda *a, **kw: pytest.fail("Docker started"))
    spec = RunSpec(task="Report", workdir=workspace, sandbox="docker", model="offline",
                   api_base="https://example.invalid", pricing_per_token={"input": 0}, max_cost_usd=0)
    with pytest.raises(ValueError, match="Zero budget"):
        run_agent(spec)


def test_unique_model_id_is_still_supported_and_zero_budget_checks_extra_costs(workspace):
    spec = RunSpec(task="Report", workdir=workspace, model="offline", max_cost_usd=0)
    assert _resolve_provider_bundle(spec).alias == "local"
    spec.features.verifier = True
    with pytest.raises(ValueError, match="verifier"):
        _resolve_provider_bundle(spec)
