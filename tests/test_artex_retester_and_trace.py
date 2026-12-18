"""Tests for ARTEX-style Independent 3-state Retester (`verify_claim`) and 0-token `tools trace`."""
from __future__ import annotations

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from rill.packs.security.tools import main as tools_main
from rill.packs.security.tools import trace_location
from rill.policies.verifier import (
    IndependentRetester,
    _retester_git_inspect,
    _retester_read_file_window,
    _retester_search_code,
    build_verify_claim_tool_handler,
    verify_claim_tool_meta,
)
from rill.runner import FeatureConfig, RunSpec, _run_local
from rill.runtime.agent import Agent


def _init_git_repo(repo: Path) -> tuple[str, str]:
    repo.mkdir(parents=True, exist_ok=True)

    def _git(*args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    _git("init")
    _git("config", "user.email", "tester@example.com")
    _git("config", "user.name", "Tester")

    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "handler.cpp").write_text(
        "#include <cstring>\n"
        "int CopyPayload(char *dst, const char *src, int len) {\n"
        "    memcpy(dst, src, len);\n"
        "    return 0;\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "src" / "ipc.cpp").write_text(
        "int OnRemoteRequest(char *dst, const char *src, int len) {\n"
        "    if (!VerifyAccessToken()) { return -1; }\n"
        "    return CopyPayload(dst, src, len);\n"
        "}\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "feat: add CopyPayload handler and IPC entrypoint")
    intro_sha = _git("rev-parse", "HEAD")

    # Second commit: pure formatting / indentation tweak on the memcpy line
    (repo / "src" / "handler.cpp").write_text(
        "#include <cstring>\n"
        "int CopyPayload(char *dst, const char *src, int len) {\n"
        "        memcpy(dst, src, len);\n"
        "    return 0;\n"
        "}\n",
        encoding="utf-8",
    )
    _git("add", "src/handler.cpp")
    _git("commit", "-m", "style: clang-format whitespace indent")
    fmt_sha = _git("rev-parse", "HEAD")
    return intro_sha, fmt_sha


def test_tools_trace_extracts_function_callers_and_penetrates_format_commit(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "repo"
    intro_sha, fmt_sha = _init_git_repo(repo)
    assert intro_sha != fmt_sha

    res = trace_location(repo, "src/handler.cpp", 3, radius=10, max_callers=5)
    assert res["enclosing_function"]["name"] == "CopyPayload"
    assert res["enclosing_function"]["header_line"] == 2
    assert res["callers_summary"]["caller_count"] >= 1
    ipc_caller = res["callers_summary"]["callers"][0]
    assert ipc_caller["file"] == "src/ipc.cpp"
    assert "if" in ipc_caller["guards_nearby"]

    gp = res["git_provenance"]
    assert gp["is_git_repo"] is True
    # blame -w ignores pure indentation change and points directly to intro_sha
    assert gp["blame_w_cc"]["sha"] == intro_sha
    assert gp["recommended_introducing_commit"] == intro_sha

    # CLI entry works and prints structured JSON
    assert tools_main(["trace", str(repo), "src/handler.cpp:3", "--json"]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["enclosing_function"]["name"] == "CopyPayload"

    # Path traversal is rejected
    with pytest.raises(ValueError, match="escapes"):
        trace_location(repo, "../outside.cpp", 1)


def test_retester_tools_enforce_strict_workspace_containment(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (tmp_path / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")
    (ws / "a.c").write_text("int ok() { return 1; }\n", encoding="utf-8")

    r1 = json.loads(_retester_read_file_window(ws, {"path": "../secret.txt"}))
    assert r1["ok"] is False and "escapes" in r1["error"]

    r2 = json.loads(_retester_search_code(ws, {"query": "TOP_SECRET", "subdir": ".."}))
    assert r2["ok"] is False and "escapes" in r2["error"]

    r3 = json.loads(_retester_git_inspect(ws, {"mode": "show", "commit": "abc;rm -rf /"}))
    assert r3["ok"] is False and "invalid commit SHA" in r3["error"]


class _ScriptedLLMServer:
    """Tiny local HTTP server scripting multi-turn OpenAI or Anthropic tool-use responses."""

    def __init__(self, script: list[dict[str, Any]]) -> None:
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                parent.requests.append({"path": self.path, "body": body})
                idx = min(len(parent.requests) - 1, len(parent.script) - 1)
                payload = json.dumps(parent.script[idx]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_independent_retester_openai_tool_loop_refutes_with_evidence(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    intro_sha, _ = _init_git_repo(repo)
    monkeypatch.setenv("FAKE_VER_KEY", "test-key")

    srv = _ScriptedLLMServer([
        # Turn 1: Retester calls search_code to check callers of CopyPayload
        {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "search_code",
                            "arguments": json.dumps({"query": "CopyPayload"}),
                        },
                    }],
                }
            }],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        },
        # Turn 2: Retester checks git_inspect blame on src/handler.cpp:3
        {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "call_2",
                        "type": "function",
                        "function": {
                            "name": "git_inspect",
                            "arguments": json.dumps({"mode": "blame", "path": "src/handler.cpp", "line": 3}),
                        },
                    }],
                }
            }],
            "usage": {"prompt_tokens": 150, "completion_tokens": 20},
        },
        # Turn 3: Retester emits strict 3-state verdict JSON
        {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": json.dumps({
                        "verdict": "refuted",
                        "confidence": "high",
                        "evidence": ["src/ipc.cpp:2 enforces VerifyAccessToken before CopyPayload"],
                        "objections": ["Caller enforces access token verification"],
                        "introducing_commit_ok": True,
                    }),
                }
            }],
            "usage": {"prompt_tokens": 180, "completion_tokens": 40},
        },
    ])
    try:
        retester = IndependentRetester(repo, max_turns=5, timeout_s=30.0)
        handler = build_verify_claim_tool_handler(
            retester,
            cfg_getter=lambda: {
                "model": "test-model",
                "api_base": srv.base_url,
                "api_key_env": "FAKE_VER_KEY",
                "provider": "openai-chat",
            },
        )
        out = json.loads(handler({
            "file_path": "src/handler.cpp",
            "line": 3,
            "cwe": "CWE-862",
            "introducing_commit": intro_sha,
            "claim": "Unauthenticated IPC caller reaches CopyPayload",
        }, 1))
        assert out["ok"] is True
        assert out["verdict"] == "refuted"
        assert out["approved"] is False
        assert out["turns"] == 3
        assert out["tool_calls"] == 2
        assert srv.requests[0]["body"]["max_tokens"] == 8192
        # Turn 1 already includes pre-loaded source window, git blame, and claimed commit diff!
        turn1_user = srv.requests[0]["body"]["messages"][1]["content"]
        assert "Pre-Loaded Ground-Truth Context" in turn1_user
        assert "memcpy(dst, src, len)" in turn1_user
        assert intro_sha in turn1_user
        # Verify tool output actually reached turn 2 & turn 3 messages
        turn2_msgs = srv.requests[1]["body"]["messages"]
        assert any("VerifyAccessToken" in str(m.get("content", "")) for m in turn2_msgs)
        turn3_msgs = srv.requests[2]["body"]["messages"]
        assert any(intro_sha in str(m.get("content", "")) for m in turn3_msgs)
    finally:
        srv.close()


def test_independent_retester_anthropic_confirmed_and_inconclusive_on_exhaustion(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("FAKE_ANT_KEY", "ant-key")

    # 1. Anthropic multi-turn -> confirmed
    srv_ok = _ScriptedLLMServer([
        {
            "content": [
                {"type": "tool_use", "id": "tu_1", "name": "read_file_window", "input": {"path": "src/handler.cpp", "start_line": 1, "end_line": 10}}
            ],
            "usage": {"input_tokens": 90, "output_tokens": 20},
        },
        {
            "content": [
                {"type": "text", "text": json.dumps({
                    "verdict": "confirmed",
                    "confidence": "high",
                    "evidence": ["src/handler.cpp:3 calls memcpy(dst, src, len) with unchecked signed len"],
                    "objections": [],
                    "introducing_commit_ok": None,
                })}
            ],
            "usage": {"input_tokens": 140, "output_tokens": 35},
        },
    ])
    try:
        rt = IndependentRetester(repo, max_turns=4, timeout_s=30.0)
        res = rt.retest(
            "Location: src/handler.cpp:3\nClaim: unchecked memcpy length",
            cfg={"model": "claude-test", "api_base": srv_ok.base_url, "api_key_env": "FAKE_ANT_KEY", "provider": "anthropic"},
        )
        assert srv_ok.requests[0]["path"] == "/v1/messages"
        assert res["verdict"] == "confirmed"
        assert res["approved"] is True
        assert res["tool_calls"] == 1
    finally:
        srv_ok.close()

    # 2. Exhausted turns without valid JSON -> strictly inconclusive (never silently confirmed)
    srv_inc = _ScriptedLLMServer([
        {"choices": [{"message": {"role": "assistant", "content": "Still thinking..."}}]},
        {"choices": [{"message": {"role": "assistant", "content": "Not sure yet"}}]},
    ])
    try:
        rt2 = IndependentRetester(repo, max_turns=2, timeout_s=30.0)
        res2 = rt2.retest(
            "Location: src/handler.cpp:3\nClaim: ambiguous",
            cfg={"model": "m", "api_base": srv_inc.base_url, "api_key_env": "FAKE_ANT_KEY", "provider": "openai-chat"},
        )
        assert res2["verdict"] == "inconclusive"
        assert res2["approved"] is False
    finally:
        srv_inc.close()


def test_runner_registers_verify_claim_tool_when_verifier_enabled(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline")
    seen_tools: list[str] = []

    def _capture(agent: Agent) -> int:
        seen_tools.extend(t["name"] for t in agent.tools)
        return 0

    monkeypatch.setattr(Agent, "run", _capture)
    _run_local(RunSpec(
        task="Audit",
        workdir=ws,
        session_dir=tmp_path / "sess",
        provider_preset="deepseek",
        profile="security",
        enable_extensions=False,
        features=FeatureConfig(verifier=True, surface_map=False),
    ))
    assert "verify_claim" in seen_tools
    assert "blackboard" in seen_tools
    assert verify_claim_tool_meta().allowed_in_settlement is False
