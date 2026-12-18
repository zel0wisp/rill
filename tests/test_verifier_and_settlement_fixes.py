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


def test_campaign_restores_surface_map_ledger_prompt_and_unlimited_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rill.packs.security.subagent import SharedBudgetPool, SubAgentCoordinatorModule
    from rill.service.manager import RillService, TaskRequest

    captured_specs: list[Any] = []

    def _fake_run_agent(spec: Any) -> dict[str, Any]:
        captured_specs.append(spec)
        return {"status": "done", "turns": 2, "elapsed_s": 1.0, "cost_usd": 0.0, "reply": "Done.\n[CAMPAIGN_COMPLETE]"}

    monkeypatch.setattr(campaign_mod, "run_agent", _fake_run_agent)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "vuln.cpp").write_text("void OnRemoteRequest() { memcpy(a, b, n); }\n", encoding="utf-8")

    # 1. Campaign in security+audit mode enables surface_map and includes ledger/scratch note even under require_acceptance
    out = tmp_path / "camp_sec"
    cfg = CampaignConfig(
        task="Audit repo",
        workdir=ws,
        campaign_dir=out,
        sandbox="local",
        profile="security",
        mode="audit",
        require_acceptance=True,
        max_waves=1,
        max_total_cost_usd=None,
    )
    run_campaign(cfg)
    assert len(captured_specs) == 1
    assert captured_specs[0].features.surface_map is True
    assert "$RILL_LEDGER_FILE" in captured_specs[0].task
    assert "$RILL_CAMPAIGN_SCRATCH" in captured_specs[0].task

    # 2. SharedBudgetPool honors max_total_cost_usd=None (unlimited) and formats cleanly
    pool = SharedBudgetPool(out / "campaign_meta" / "budget.json")
    assert pool.stats()["max_total_cost_usd"] is None
    pool.record_spend(1, 5.0, "done")
    ok, reason, _seq = pool.reserve("extra_shard")
    assert ok is True, reason
    sub_mod = SubAgentCoordinatorModule(
        tmp_path / "sess",
        provider_preset="deepseek",
        model="deepseek-v4-flash",
        max_subagents=12,
        max_total_cost_usd=None,
    )
    assert "shared cost cap unlimited" in sub_mod.prompt_addon()

    # 3. RillService.build_campaign_config inherits config sandbox ("local") instead of hardcoding "docker"
    svc = RillService(home=tmp_path / "home")
    ccfg, meta = svc.build_campaign_config(
        TaskRequest(task="Audit", workdir=ws, kind="campaign", profile="security", mode="audit"),
        task_id="camp-test1",
        campaign_dir=tmp_path / "camp_default",
    )
    assert ccfg.sandbox == "local"
    assert meta["sandbox"] == "local"

    # 4. Verifier default timeout bumped to 120s
    assert IndependentVerifierModule(ws).timeout_s == 120.0


def test_team_tool_preserves_readonly_security_tools_without_duplicate_spawn(tmp_path: Path) -> None:
    from rill.profiles import resolve_profile
    from rill.runner import RunSpec, _attach_modules, _compose_prompt
    from rill.runtime.agent import Agent

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "ipc_stub.cpp").write_text("int OnRemoteRequest(MessageParcel &data) { memcpy(dst, src, n); }\n", encoding="utf-8")
    sess = tmp_path / "sess"
    sess.mkdir()
    (sess / "config.json").write_text(json.dumps({"workdir": str(ws)}), encoding="utf-8")
    (sess / "task.md").write_text("Audit repo", encoding="utf-8")

    ab, _ = resolve_profile("security", mode="audit", enable_subagent=False)
    spec = RunSpec(
        task="Audit repo",
        workdir=ws,
        session_dir=sess,
        mode="audit",
        profile="security",
        enable_team_tool=True,
        enable_extensions=False,
        features=ab,
    )
    agent = Agent(root=sess)
    mods = _attach_modules(agent, spec)
    prompt = _compose_prompt(spec, mods)

    assert "surface_map" in mods
    assert "security_ro_tools" in mods
    assert "subagent" not in mods
    assert "RILL_LEDGER_FILE" in agent.extra_env
    assert "RILL_SURFACE_MAP_FILE" in agent.extra_env
    assert "Static Attack-Surface Radar" in prompt
    assert "python -m rill.packs.security.tools map" in prompt
    assert "python -m rill.packs.security.tools callers" in prompt
    assert "python -m rill.packs.security.tools ledger" in prompt
    # Single-entry rule: do NOT expose duplicate CLI subagent spawning when native `team` is enabled
    assert "subagent_cli" not in prompt
    assert "tools scan" not in prompt


def test_surface_map_circuit_breaker_and_budget_pool_unlimited_fallback(tmp_path: Path) -> None:
    from rill.packs.security.subagent import SharedBudgetPool
    from rill.packs.security.surface_map import build_surface_map, render_compact_radar

    repo = tmp_path / "huge_repo"
    (repo / "sub_a").mkdir(parents=True)
    (repo / "sub_b").mkdir(parents=True)
    for i in range(6):
        (repo / "sub_a" / f"f{i}.cpp").write_text("void OnRemoteRequest() { memcpy(a, b, n); }\n", encoding="utf-8")
    (repo / "sub_b" / "huge.cpp").write_text("x" * 600_000, encoding="utf-8")

    smap = build_surface_map(repo, max_file_bytes=512_000, max_files_scanned=3, max_scan_s=10.0)
    assert smap["truncated"] is True
    assert smap["total_auditable_files"] == 3
    radar = render_compact_radar(smap)
    assert "partial:" in radar
    assert "sub_a" in radar

    smap_size = build_surface_map(repo, max_file_bytes=512_000, max_files_scanned=100, max_scan_s=10.0)
    assert smap_size["skipped_large_files"] == 1
    assert smap_size["truncated"] is False

    # Corrupt budget file fallback must preserve configured `None` (unlimited), not 0.50
    bpath = tmp_path / "budget.json"
    pool = SharedBudgetPool(bpath, max_subagents=6, max_total_cost_usd=None)
    bpath.write_text("{corrupt", encoding="utf-8")
    assert pool.stats()["max_total_cost_usd"] is None
    assert pool.stats()["max_subagents"] == 6


def test_settlement_no_new_write_triggers_tool_free_final_synthesis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When settlement exits on a blocked tool with empty reply, Agent must run one tool-free synthesis turn."""
    from rill.runtime.agent import Agent

    ws = tmp_path / "ws"
    ws.mkdir()
    sess = tmp_path / "sess"
    sess.mkdir()
    (sess / "config.json").write_text(
        json.dumps({
            "model": "test-model",
            "api_base": "http://127.0.0.1:9/v1",
            "provider": "openai-chat",
            "workdir": str(ws),
            "max_turns": 3,
            "settlement_enabled": True,
            "settlement_max_turns": 2,
            "settlement_scope": "task_deadline",
            "status_line": False,
        }),
        encoding="utf-8",
    )
    (sess / "task.md").write_text("Find the bug", encoding="utf-8")
    (sess / "prompt.md").write_text("Be concise.", encoding="utf-8")

    ag = Agent(root=sess)
    ag.start()
    seen_synthesis_flags: list[bool] = []
    call_no = {"n": 0}

    def _fake_call_model() -> dict[str, Any]:
        call_no["n"] += 1
        seen_synthesis_flags.append(bool(ag._final_synthesis_turn))
        if call_no["n"] <= 3:
            # Turns 1-2 normal, Turn 3 enters settlement and tries blocked `bash` tool -> writes_in_turn=0
            return {
                "output": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": f"call_{call_no['n']}",
                        "type": "function",
                        "function": {"name": "bash", "arguments": json.dumps({"command": "echo hi"})},
                    }],
                },
                "usage": {"input_tokens": 50, "output_tokens": 10},
                "status": "completed",
                "model": "test-model",
            }
        # Turn 4: forced tool-free final synthesis turn must emit complete report
        return {
            "output": {"role": "assistant", "content": "FINAL VERIFIED REPORT: CWE-787 in foo.cpp:42"},
            "usage": {"input_tokens": 60, "output_tokens": 20},
            "status": "completed",
            "model": "test-model",
        }

    monkeypatch.setattr(ag, "call_model", _fake_call_model)
    monkeypatch.setattr(ag, "tool_bash", lambda args, k: "hi")

    status, reply = ag.run_turn()
    assert status == "done"
    assert "FINAL VERIFIED REPORT: CWE-787" in reply
    assert ag.last_stop_reason == "settlement_no_new_write"
    assert seen_synthesis_flags == [False, False, False, True]


def test_verify_claim_batch_mode_effort_and_skip_double_verifier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Batch `verify_claim(claims=[...])` verifies multiple claims in one call, passes GLM low effort, and skips double before_finish."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from rill.policies.verifier import (
        IndependentRetester,
        _retester_effort_params,
        build_verify_claim_tool_handler,
    )
    from rill.profiles import resolve_profile
    from rill.runner import RunSpec, _attach_modules
    from rill.runtime.agent import Agent

    # 1. Profile mode-awareness: ctf disables static verifier, audit enables it
    ab_ctf, _ = resolve_profile("security", mode="ctf")
    ab_aud, _ = resolve_profile("security", mode="audit")
    assert ab_ctf.verifier is False
    assert ab_aud.verifier is True

    # 2. Low reasoning_effort mapping for GLM-5.3-flash
    glm_eff = _retester_effort_params("glm-5.3-flash", "https://open.bigmodel.cn/api/paas/v4", is_anthropic=False, effort="low")
    assert glm_eff.get("reasoning_effort") == "low"

    # 3. Batch verify_claim with 0-token caller preload
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "a.cpp").write_text("void CopyA(char *d, char *s, int n) {\n    memcpy(d, s, n);\n}\n", encoding="utf-8")
    (ws / "b.cpp").write_text("void Caller() { CopyA(x, y, z); }\nvoid CopyB(char *d, char *s, int n) {\n    memcpy(d, s, n);\n}\n", encoding="utf-8")
    monkeypatch.setenv("FAKE_BATCH_KEY", "k")

    captured: list[dict[str, Any]] = []

    class _H(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            captured.append(body)
            payload = json.dumps({
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": json.dumps({
                            "results": [
                                {"index": 0, "file_path": "a.cpp", "line": 2, "verdict": "confirmed", "confidence": "high", "evidence": ["a.cpp:2 unchecked memcpy"], "objections": [], "introducing_commit_ok": None},
                                {"index": 1, "file_path": "b.cpp", "line": 3, "verdict": "confirmed", "confidence": "high", "evidence": ["b.cpp:3 unchecked memcpy"], "objections": [], "introducing_commit_ok": None},
                            ]
                        }),
                    }
                }],
                "usage": {"prompt_tokens": 120, "completion_tokens": 60},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = HTTPServer(("127.0.0.1", 0), _H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        rt = IndependentRetester(ws, max_turns=3, timeout_s=30.0)
        handler = build_verify_claim_tool_handler(
            rt,
            cfg_getter=lambda: {
                "model": "glm-5.3-flash",
                "api_base": f"http://127.0.0.1:{srv.server_address[1]}/v1",
                "api_key_env": "FAKE_BATCH_KEY",
                "provider": "openai-chat",
            },
        )
        out = json.loads(handler({
            "claims": [
                {"file_path": "a.cpp", "line": 2, "cwe": "CWE-787", "claim": "Unbounded memcpy in CopyA"},
                {"file_path": "b.cpp", "line": 3, "cwe": "CWE-787", "claim": "Unbounded memcpy in CopyB"},
            ]
        }, 1))
        assert out["ok"] is True
        assert out["batch"] is True
        assert len(out["results"]) == 2
        assert all(r["verdict"] == "confirmed" for r in out["results"])
        assert rt.calls_run == 1 and rt.claims_checked == 2
        assert captured[0].get("reasoning_effort") == "low"
        # Cross-file reference to CopyA from b.cpp must be pre-loaded in Turn 1!
        assert "Caller()" in captured[0]["messages"][1]["content"]
    finally:
        srv.shutdown()
        srv.server_close()

    # 4. Double verification skipped when retester already ran
    sess = tmp_path / "sess"
    sess.mkdir()
    (sess / "config.json").write_text(json.dumps({"workdir": str(ws)}), encoding="utf-8")
    (sess / "task.md").write_text("Audit", encoding="utf-8")
    ag = Agent(root=sess)
    ab_aud_no_cov, _ = resolve_profile("security", mode="audit", overrides={"coverage_ledger": False})
    spec = RunSpec(task="Audit", workdir=ws, session_dir=sess, mode="audit", profile="security", enable_extensions=False, features=ab_aud_no_cov)
    mods = _attach_modules(ag, spec)
    mods["retester"].calls_run = 1
    mods["retester"].claims_checked = 2
    called_legacy = {"n": 0}
    monkeypatch.setattr(mods["verifier"], "before_finish", lambda a, r: called_legacy.__setitem__("n", called_legacy["n"] + 1) or "should not run")
    assert ag.before_finish_hook is not None
    assert ag.before_finish_hook(ag, "Final audit report") is None
    assert called_legacy["n"] == 0


def test_iter2_batch_blackboard_radar_paths_and_tier_router(tmp_path: Path) -> None:
    """Verify batch blackboard recording, relative paths in compact radar, and Turn-1 low recon -> Turn-2 base effort."""
    from types import SimpleNamespace
    from rill.core.graph_memory import ExplorationGraphStore, build_blackboard_tool_handler
    from rill.packs.security.surface_map import build_surface_map, render_compact_radar
    from rill.policies.tier_router import TierRouterModule

    # 1. Batch blackboard record
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "sub" / "a.cpp").write_text("int OnRemoteRequest() { memcpy(a, b, n); }\n", encoding="utf-8")
    store = ExplorationGraphStore(tmp_path / "bb.json")
    bb = build_blackboard_tool_handler(store, ws, actor="tester")
    res = json.loads(bb({
        "action": "record",
        "items": [
            {"kind": "finding", "summary": "Bug A in sub/a.cpp:1", "file_path": "sub/a.cpp", "line_range": "1"},
            {"kind": "refuted", "summary": "Safe helper checked"},
        ],
    }, 1))
    assert res["ok"] is True and res["recorded"] == 2
    assert store.summary()["findings"] == 1 and store.summary()["refuted"] == 1

    # 2. Compact radar shows workspace-relative paths for small repos (<=24 files)
    smap = build_surface_map(ws)
    radar = render_compact_radar(smap)
    assert "sub/a.cpp" in radar

    # 3. TierRouter uses low effort on Turn 1 recon, then restores configured base effort on Turn 2+
    tr = TierRouterModule(recon_turns=1, recon_effort="low", deep_effort="high", glm_pacing_s=0.0)
    fake_ag = SimpleNamespace(meta={"turn": 1}, cfg={"api_base": "https://api.example.com/v1", "model": "m", "reasoning_effort": "medium"})
    ov1 = tr.select_model(fake_ag)
    assert ov1 == {"reasoning_effort": "low"}
    fake_ag.cfg["reasoning_effort"] = "low"
    fake_ag.meta["turn"] = 2
    ov2 = tr.select_model(fake_ag)
    assert ov2 == {"reasoning_effort": "medium"}


def test_iter3_coverage_ledger_skips_tests_and_scales_for_large_repos(tmp_path: Path) -> None:
    """CoverageLedger skips test/fuzz dirs, keeps 100% gate for <=24 files, and scales cleanly for large repos."""
    from rill.policies.coverage_ledger import CoverageLedgerModule

    # 1. Small repo (<=24 files) skips tests and enforces 100% even if confirmed > 0
    small = tmp_path / "small"
    (small / "src").mkdir(parents=True)
    (small / "test" / "unittest").mkdir(parents=True)
    (small / "src" / "a.cpp").write_text("int a() { return 1; }\n", encoding="utf-8")
    (small / "src" / "a.h").write_text("int a();\n", encoding="utf-8")
    (small / "test" / "unittest" / "a_test.cpp").write_text("void test() {}\n", encoding="utf-8")
    cov_s = CoverageLedgerModule(small, storage_dir=tmp_path / "s_meta", confirmed_count_fn=lambda: 1)
    assert set(cov_s.files.keys()) == {"src/a.cpp", "src/a.h"}
    cov_s.mark("src/a.cpp", "skimmed")
    assert cov_s.before_finish(None, "report") is not None  # 1/2 < 100%
    cov_s.mark("src/a.h", "skimmed")
    assert cov_s.before_finish(None, "report") is None  # 2/2 == 100%

    # 2. Large repo (>24 files) prioritizes impl files over headers and unlocks early when confirmed > 0
    large = tmp_path / "large"
    (large / "src").mkdir(parents=True)
    (large / "include").mkdir(parents=True)
    (large / "fuzztest").mkdir(parents=True)
    for i in range(40):
        (large / "src" / f"mod_{i:02d}.cpp").write_text("void f() {}\n", encoding="utf-8")
        (large / "include" / f"mod_{i:02d}.h").write_text("void f();\n", encoding="utf-8")
    (large / "fuzztest" / "fuzzer.cpp").write_text("void fuzz() {}\n", encoding="utf-8")

    confirmed = {"n": 0}
    cov_l = CoverageLedgerModule(large, storage_dir=tmp_path / "l_meta", confirmed_count_fn=lambda: confirmed["n"])
    assert len(cov_l.files) == 40
    assert all(k.endswith(".cpp") and k.startswith("src/") for k in cov_l.files)
    # 13/40 = 32.5%: blocked when 0 confirmed (<50%), allowed once retester confirms a finding (>=30%)
    for i in range(13):
        cov_l.mark(f"src/mod_{i:02d}.cpp", "skimmed")
    assert cov_l.before_finish(None, "report") is not None
    confirmed["n"] = 1
    assert cov_l.before_finish(None, "report") is None




