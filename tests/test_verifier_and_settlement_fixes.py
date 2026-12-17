"""Regression tests for verifier line-windowing, Anthropic/reasoning support, and campaign settlement scope."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

import rill.campaign as campaign_mod
from rill.campaign import CampaignConfig, run_campaign
from rill.core.settlement import build_settlement_prompt
from rill.policies.verifier import IndependentVerifierModule, _collect_ground_truth_snippets


def test_verifier_snippets_include_deep_cited_lines_in_large_file(tmp_path: Path) -> None:
    src = tmp_path / "services" / "audio_service.cpp"
    src.parent.mkdir(parents=True, exist_ok=True)
    # Create a >150 KB, 1600-line C++ file with a distinct marker at line 1282
    lines = [f"// padding line {i:04d} " + ("x" * 90) for i in range(1, 1601)]
    lines[1281] = "void VulnerableRemoveUnlocked(int id) { muteControlSet_.erase(id); } // TARGET_1282"
    src.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert src.stat().st_size > 150_000

    reply = "Found race condition at services/audio_service.cpp:1282 missing mutex."
    snippet = _collect_ground_truth_snippets(tmp_path, reply)
    assert "TARGET_1282" in snippet
    assert "1282:" in snippet
    assert "showing cited windows" in snippet


def _serve_once(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[HTTPServer, str, threading.Thread]:
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    return server, f"http://127.0.0.1:{port}", th


def test_verifier_supports_anthropic_protocol_and_dedups_v1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class _AnthropicHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            seen["path"] = self.path
            seen["x_api_key"] = self.headers.get("x-api-key")
            seen["anthropic_version"] = self.headers.get("anthropic-version")
            seen["body"] = body
            resp = {
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": '{"approved": true, "objections": []}'}],
                "usage": {"input_tokens": 120, "output_tokens": 20, "cache_read_input_tokens": 40},
            }
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    server, base_url, _ = _serve_once(_AnthropicHandler)
    try:
        monkeypatch.setenv("TEST_VERIFIER_ANTHROPIC_KEY", "sk-ant-dummy")
        ver = IndependentVerifierModule(tmp_path)
        res = ver.verify(
            "Audit target",
            "No findings.",
            cfg={
                "model": "deepseek-v4-pro",
                "api_base": f"{base_url}/v1",
                "api_key_env": "TEST_VERIFIER_ANTHROPIC_KEY",
                "provider": "anthropic",
            },
        )
        assert res["status"] == "passed"
        assert res["approved"] is True
        assert seen["path"] == "/v1/messages"
        assert seen["x_api_key"] == "sk-ant-dummy"
        assert seen["anthropic_version"] == "2023-06-01"
        assert seen["body"]["max_tokens"] == 8192
    finally:
        server.shutdown()


def test_verifier_reasoning_content_fallback_and_max_tokens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class _ReasoningHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            seen["path"] = self.path
            seen["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
            resp = {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "reasoning_content": 'Checked file.\n{"approved": false, "objections": ["bounds check exists"]}',
                    }
                }],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            }
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    server, base_url, _ = _serve_once(_ReasoningHandler)
    try:
        monkeypatch.setenv("TEST_VERIFIER_OAI_KEY", "sk-oai-dummy")
        ver = IndependentVerifierModule(tmp_path)
        res = ver.verify(
            "Audit target",
            "Claimed bug.",
            cfg={
                "model": "deepseek-v4-pro",
                "api_base": f"{base_url}/v1",
                "api_key_env": "TEST_VERIFIER_OAI_KEY",
                "provider": "openai-chat",
            },
        )
        assert seen["path"] == "/v1/chat/completions"
        assert seen["body"]["max_tokens"] == 8192
        assert res["status"] == "failed"
        assert res["approved"] is False
        assert res["objections"] == ["bounds check exists"]
    finally:
        server.shutdown()


def test_campaign_wave1_with_turn_cap_uses_per_run_budget_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_scopes: list[str] = []

    def _fake_run_agent(spec: Any) -> dict[str, Any]:
        captured_scopes.append(spec.settlement_scope)
        idx = len(captured_scopes)
        if idx < 2:
            return {"status": "done", "turns": 45, "elapsed_s": 10.0, "cost_usd": 0.0, "reply": "Wave 1 handoff summary with remaining work."}
        return {"status": "done", "turns": 5, "elapsed_s": 5.0, "cost_usd": 0.0, "reply": "Done.\n[CAMPAIGN_COMPLETE]"}

    monkeypatch.setattr(campaign_mod, "run_agent", _fake_run_agent)
    ws = tmp_path / "ws"
    ws.mkdir()
    out = tmp_path / "camp"
    cfg = CampaignConfig(
        task="Multi-wave audit",
        workdir=ws,
        campaign_dir=out,
        sandbox="local",
        profile="neutral",
        max_total_wall_s=1500,  # Intentionally < default wave_max_wall_s (3600)
        wave_max_wall_s=3600,
        wave_max_turns=45,
        max_waves=3,
        max_total_cost_usd=None,
    )
    summary = run_campaign(cfg)
    assert summary["status"] == "completed_by_model"
    assert captured_scopes == ["per_run_budget", "per_run_budget"]
    prompt = build_settlement_prompt("per_run_budget", turns_remaining=4)
    assert "[CAMPAIGN_COMPLETE]" in prompt
