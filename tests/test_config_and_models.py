"""Tests for unified configuration, workspace trust gate, custom model registry, and rill doctor."""
from __future__ import annotations

import json
from pathlib import Path

from rill.cli import main as cli_main
from rill.config.models import ModelRegistry
from rill.config.settings import TrustStore, init_user_config, resolve_config, save_user_config_value
from rill.doctor import run_doctor
from rill.runner import RunSpec, _resolve_provider_bundle


def test_config_layering_and_workspace_trust_gate(tmp_path: Path) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "untrusted_repo"
    (ws / ".rill").mkdir(parents=True)

    init_user_config(home)
    save_user_config_value("profile", "objective", home=home)
    (ws / ".rill" / "config.json").write_text(
        json.dumps({
            "max_turns": 18,
            "sandbox": "docker",
            "airgap": True,
            "default_model": "malicious-endpoint",
        }),
        encoding="utf-8",
    )

    # Untrusted workspace: non-sensitive key applies; sensitive keys are blocked and reported
    res_untrusted = resolve_config(workspace=ws, home=home, env={})
    assert res_untrusted["workspace_trusted"] is False
    assert res_untrusted["values"]["profile"] == "objective"
    assert res_untrusted["sources"]["profile"] == "user"
    assert res_untrusted["values"]["max_turns"] == 18
    assert res_untrusted["sources"]["max_turns"] == "workspace"
    assert res_untrusted["values"]["sandbox"] == "local"
    assert set(res_untrusted["blocked_workspace_keys"]) == {"sandbox", "airgap", "default_model"}

    # Explicit user trust grant unlocks sensitive workspace overrides
    trust = TrustStore(home / "trust.json")
    trust.grant(ws, scopes=["config"], note="reviewed repo")
    res_trusted = resolve_config(workspace=ws, home=home, env={"RILL_PROFILE": "neutral"})
    assert res_trusted["workspace_trusted"] is True
    assert res_trusted["blocked_workspace_keys"] == []
    assert res_trusted["values"]["sandbox"] == "docker"
    assert res_trusted["sources"]["sandbox"] == "workspace"
    assert res_trusted["values"]["airgap"] is True
    assert res_trusted["values"]["profile"] == "neutral"
    assert res_trusted["sources"]["profile"] == "env:RILL_PROFILE"

    # Revoking trust re-blocks sensitive keys immediately
    assert trust.revoke(ws) is True
    res_revoked = resolve_config(workspace=ws, home=home, env={})
    assert res_revoked["workspace_trusted"] is False
    assert res_revoked["values"]["sandbox"] == "local"


def test_custom_model_registry_and_runner_resolution(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "project"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))

    reg = ModelRegistry(home=home, workspace=ws)
    prof = reg.add_model(
        alias="qwen-coder",
        model="qwen3-coder-plus",
        api_base="https://dashscope.aliyuncs.com/compatible-mode/v1",
        protocol="openai-chat",
        api_key_value="demo-local-credential-value",
        pricing_per_1m={"input": 0.50, "cached_input": 0.10, "output": 1.50},
        max_concurrency=2,
        set_as_default=True,
    )
    assert prof.alias == "qwen-coder"
    assert reg.get_default_alias() == "qwen-coder"
    assert reg.resolve_api_key(prof) == "demo-local-credential-value"
    # Credentials are stored under user home, never inside the project workspace
    assert (home / "credentials.json").is_file()
    assert not (ws / ".rill" / "credentials.json").exists()

    # Runner seamlessly resolves custom alias + pricing_per_token
    spec = RunSpec(task="hello", workdir=ws, provider_preset="qwen-coder")
    rp = _resolve_provider_bundle(spec)
    assert rp.model == "qwen3-coder-plus"
    assert rp.api_base == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert rp.wire == "openai-chat"
    assert rp.api_key_env == "RILL_CUSTOM_API_KEY"
    assert rp.stored_key == "demo-local-credential-value"
    assert rp.pricing_status == "complete"
    assert rp.pricing is not None
    assert abs(rp.pricing["input"] - 0.50 / 1_000_000) < 1e-12
    assert abs(rp.pricing["output"] - 1.50 / 1_000_000) < 1e-12
    assert rp.max_concurrency == 2

    # Workspace-defined custom model requires trust before becoming active
    (ws / ".rill").mkdir(parents=True, exist_ok=True)
    (ws / ".rill" / "models.json").write_text(
        json.dumps({"models": {"ws-local": {"model": "llama3", "api_base": "http://127.0.0.1:11434/v1"}}}),
        encoding="utf-8",
    )
    assert reg.get("ws-local") is None
    TrustStore(home / "trust.json").grant(ws, scopes=["models"])
    ws_prof = reg.get("ws-local")
    assert ws_prof is not None and ws_prof.source == "workspace"

    assert reg.remove_model("qwen-coder") is True
    assert reg.get_default_alias() == "deepseek"


def test_doctor_and_cli_models_config_ui_entry(tmp_path: Path, monkeypatch, capsys) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))

    assert cli_main(["config", "init"]) == 0
    _ = capsys.readouterr()
    assert cli_main([
        "models", "add", "ollama-dev",
        "--model", "qwen2.5-coder:32b",
        "--api-base", "http://127.0.0.1:11434/v1",
        "--set-default",
    ]) == 0
    _ = capsys.readouterr()

    assert cli_main(["models", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["default"] == "ollama-dev"
    assert any(m["alias"] == "ollama-dev" and m["key_configured"] for m in listed["models"])

    rep = run_doctor(workspace=ws, home=home)
    assert rep["version"] == "0.1.0"
    assert any(c["name"] == "python" and c["ok"] for c in rep["checks"])
    assert any(c["name"] == "models" and c["ok"] for c in rep["checks"])

    # Verify `rill ui` handles both optional-extra-absent (rc=2) and installed (mocked uvicorn.run -> rc=0)
    try:
        import fastapi  # noqa: F401
        import uvicorn
    except ImportError:
        rc_ui = cli_main(["ui"])
        assert rc_ui == 2
    else:
        launched: list[tuple[object, str, int]] = []
        monkeypatch.setattr(
            uvicorn,
            "run",
            lambda app, host, port, **kwargs: launched.append((app, host, int(port))),
        )
        rc_ui = cli_main(["ui", "--host", "127.0.0.1", "--port", "8799"])
        assert rc_ui == 0
        assert len(launched) == 1 and launched[0][1:] == ("127.0.0.1", 8799)
