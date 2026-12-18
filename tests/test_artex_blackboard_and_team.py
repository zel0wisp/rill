"""Tests for ARTEX-inspired shared blackboard, Hot/Cold folding, team fanout, write-back, and tool guards."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from rill.core.budget import BudgetLedger
from rill.core.graph_memory import (
    ExplorationGraphStore,
    blackboard_tool_meta,
    blackboard_tool_spec,
    build_blackboard_tool_handler,
)
from rill.core.team import TeamManager, TeammateHandle, build_team_tool_handler
from rill.core.tool_meta import ToolMeta
from rill.packs.security.subagent import PersistentProjectLedger
from rill.packs.security.surface_map import SurfaceMapModule
from rill.runner import FeatureConfig, RunSpec, _run_local
from rill.runtime.agent import Agent


def test_blackboard_hot_cold_lifecycle_and_digest(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    target = ws / "parser.c"
    target.write_text("int parse(char *buf) { return 0; }\n", encoding="utf-8")

    store = ExplorationGraphStore(tmp_path / "blackboard.json")
    ev = store.record_evidence(
        kind="file_excerpt",
        summary="parse entry",
        rel_path="parser.c",
        line_range="1",
        workspace=ws,
    )
    finding = store.add_node(
        kind="finding",
        state="active",
        summary="Unchecked length in parse()",
        evidence_ids=[ev["evidence_id"]],
        source="auditor-1",
    )
    # Two settled cold facts (not connected to live finding)
    f1 = store.add_node(kind="fact", state="settled", summary="Checked utils.c: no IPC surface", source="w1")
    f2 = store.add_node(kind="refuted", state="refuted", summary="Checked helper.c: length validated before copy", source="w2")

    # Round 0: stamps cold_since_round=0, does not fold yet because min_cold_rounds=2
    r0 = store.maintain_and_fold(min_cold_rounds=2, min_block_size=2)
    assert r0["folded_count"] == 0
    assert finding["id"] in store.compute_hot_set()
    assert f1["id"] not in store.compute_hot_set()

    # Advance 2 rounds -> cold nodes age to 2 -> fold deterministically into a digest node
    store.advance_round(2)
    r2 = store.maintain_and_fold(min_cold_rounds=2, min_block_size=2)
    assert r2["folded_count"] == 2
    assert r2["digest_id"] is not None

    # Raw nodes and evidence are never deleted
    raw = store.load()
    assert f1["id"] in raw["nodes"] and f2["id"] in raw["nodes"]
    assert ev["evidence_id"] in raw["evidence"]
    covers = [e for e in raw["edges"] if e["rel"] == "covers" and e["from"] == r2["digest_id"]]
    assert {e["to"] for e in covers} == {f1["id"], f2["id"]}

    digest = store.render_blackboard_digest(max_chars=2400)
    assert "Findings:" in digest
    assert "Unchecked length in parse()" in digest
    assert "parser.c:1" in digest
    assert "Folded History Digests:" in digest


def test_blackboard_native_tool_and_settlement_allowance(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "ipc.cpp").write_text("void OnRemoteRequest() {}\n", encoding="utf-8")

    store = ExplorationGraphStore(tmp_path / "bb.json")
    handler = build_blackboard_tool_handler(store, ws, actor="parent")
    meta = blackboard_tool_meta()
    assert meta.allowed_in_settlement is True
    assert meta.writes_state is True
    assert blackboard_tool_spec()["name"] == "blackboard"

    rec = json.loads(handler({
        "action": "record",
        "kind": "finding",
        "state": "active",
        "summary": "Missing caller check in OnRemoteRequest",
        "file_path": "ipc.cpp",
        "line_range": "1",
    }, 1))
    assert rec["ok"] is True
    nid = rec["node"]["id"]
    assert len(rec["node"]["evidence_ids"]) == 1

    upd = json.loads(handler({
        "action": "update",
        "node_id": nid,
        "state": "confirmed",
        "summary": "Confirmed missing VerifyAccessToken in OnRemoteRequest",
    }, 2))
    assert upd["ok"] is True
    assert upd["node"]["state"] == "confirmed"

    # Record & supersede a lesson
    les = json.loads(handler({
        "action": "record",
        "kind": "lesson",
        "scope": "ipc",
        "summary": "All stubs check permissions in proxy",
    }, 3))
    sup = json.loads(handler({
        "action": "supersede",
        "node_id": les["node"]["id"],
        "summary": "Proxy checks are client-side only; stub must re-verify",
        "counter_example": "ipc.cpp:1 trusts raw MessageParcel",
    }, 4))
    assert sup["ok"] is True

    read_res = json.loads(handler({"action": "read"}, 5))
    assert read_res["ok"] is True
    assert "Confirmed missing VerifyAccessToken" in read_res["digest"]
    assert read_res["summary"]["superseded_nodes"] == 1


def test_team_fanout_inherits_blackboard_and_writes_back(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "net.cpp").write_text("int handle() { return 1; }\n", encoding="utf-8")

    bb = ExplorationGraphStore(tmp_path / "blackboard.json")
    bb.add_node(kind="fact", state="settled", summary="Already audited auth.cpp (clean)", source="parent")
    budget = BudgetLedger(tmp_path / "budget.json", max_total_cost_usd=1.0, hard_limit=True)
    seen_digests: dict[str, str] = {}
    done_names: list[str] = []

    def fake_worker(handle: TeammateHandle, spec: dict[str, Any]) -> dict[str, Any]:
        seen_digests[handle.name] = str(spec.get("blackboard_digest") or "")
        time.sleep(0.02)
        return {
            "status": "done",
            "turns": 3,
            "cost_usd": 0.01,
            "cost_known": True,
            "reply": f"Audited shard for {handle.name}",
        }

    mgr = TeamManager(
        team_dir=tmp_path / "team",
        workdir=ws,
        budget_ledger=budget,
        worker_runner=fake_worker,
        max_members=6,
        max_concurrency=2,
        blackboard_digest_fn=lambda: bb.render_blackboard_digest(max_chars=1200),
        on_member_done=lambda h: (
            done_names.append(h.name),
            bb.add_node(kind="fact", state="settled", summary=f"Done {h.name}: {h.reply}", source=h.name),
        ),
    )
    handler = build_team_tool_handler(mgr)
    try:
        out = json.loads(handler({
            "action": "fanout",
            "wait_all": True,
            "timeout_s": 10,
            "specs": [
                {"name": "shard-a", "role": "IPC auditor", "task": "Audit net.cpp"},
                {"name": "shard-b", "role": "Parser auditor", "task": "Audit parser.cpp"},
            ],
        }, 1))
        assert out["ok"] is True
        assert out["waited"] is True
        assert out["timed_out"] is False
        assert set(out["spawned"]) == {"shard-a", "shard-b"}
        assert len(out["members"]) == 2
        assert all(m["status"] == "done" for m in out["members"])
        assert "Already audited auth.cpp" in seen_digests["shard-a"]
        assert "Already audited auth.cpp" in seen_digests["shard-b"]
        assert set(done_names) == {"shard-a", "shard-b"}
        assert bb.summary()["total_nodes"] == 3
    finally:
        mgr.shutdown_all()


def test_team_defaults_effort_to_low_and_respects_override(tmp_path: Path) -> None:
    budget = BudgetLedger(tmp_path / "b.json", max_total_cost_usd=1.0, hard_limit=True)
    seen_efforts: dict[str, str] = {}

    def fake_worker(handle: TeammateHandle, spec: dict[str, Any]) -> dict[str, Any]:
        seen_efforts[handle.name] = str(spec.get("effort"))
        return {"status": "done", "turns": 1, "cost_usd": 0.0, "cost_known": True, "reply": "ok"}

    mgr = TeamManager(team_dir=tmp_path / "t", workdir=tmp_path, budget_ledger=budget, worker_runner=fake_worker)
    try:
        mgr.fanout(
            [
                {"name": "fast-scan", "role": "scanner", "task": "scan"},
                {"name": "deep-check", "role": "verifier", "task": "verify", "effort": "high"},
            ],
            wait_all=True,
            timeout_s=5,
        )
        assert seen_efforts == {"fast-scan": "low", "deep-check": "high"}
    finally:
        mgr.shutdown_all()


def test_agent_executes_multiple_readonly_tools_in_parallel_preserving_order(tmp_path: Path) -> None:
    sess = tmp_path / "sess"
    sess.mkdir()
    (sess / "config.json").write_text(json.dumps({"status_line": False}), encoding="utf-8")
    (sess / "prompt.md").write_text("system", encoding="utf-8")
    ag = Agent(root=sess)

    def slow_ro(args: dict[str, Any], _k: int) -> str:
        time.sleep(0.25)
        return f"done:{args.get('id')}"

    ag.register_tool(
        {"type": "function", "name": "slow_ro", "description": "ro", "parameters": {"type": "object", "properties": {"id": {"type": "string"}}}},
        slow_ro,
        ToolMeta(name="slow_ro", read_only=True),
    )

    class _FakeProvider:
        def user(self, parts: list[dict[str, Any]]) -> dict[str, Any]:
            return {"role": "user", "content": parts}

        def digest(self, resp: dict[str, Any], _keep_reasoning: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
            return list(resp["output_items"]), list(resp["tool_calls"]), str(resp["reply"])

        def tool_result(self, call_id: str, output: str) -> dict[str, Any]:
            return {"type": "function_call_output", "call_id": call_id, "output": output}

        def add_note(self, agent: Agent, text: str) -> None:
            agent.items.append({"role": "developer", "content": text})

    calls_seq = [
        {
            "output_items": [],
            "tool_calls": [
                {"call_id": "c1", "name": "slow_ro", "arguments": '{"id":"1"}'},
                {"call_id": "c2", "name": "slow_ro", "arguments": '{"id":"2"}'},
                {"call_id": "c3", "name": "slow_ro", "arguments": '{"id":"3"}'},
            ],
            "reply": "",
            "status": "completed",
            "usage": {},
        },
        {"output_items": [], "tool_calls": [], "reply": "all done", "status": "completed", "usage": {}},
    ]
    ag.provider = _FakeProvider()
    ag.call_model = lambda: calls_seq.pop(0)  # type: ignore[method-assign]
    ag.state_loaded = True

    t0 = time.monotonic()
    status, reply = ag.submit("go")
    dt = time.monotonic() - t0

    assert status in ("done", "replied") and reply == "all done"
    # 3 × 0.25s in parallel must finish well under 0.65s (sequential would be >= 0.75s)
    assert dt < 0.65, f"Expected parallel execution < 0.65s, got {dt:.2f}s"
    outs = [it for it in ag.items if it.get("type") == "function_call_output"]
    assert [(o["call_id"], o["output"]) for o in outs] == [
        ("c1", "done:1"),
        ("c2", "done:2"),
        ("c3", "done:3"),
    ]


def test_runner_team_writeback_syncs_blackboard_and_persistent_ledger(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "vuln.cpp").write_text("void copy_it(char *d, char *s, int n) { memcpy(d, s, n); }\n", encoding="utf-8")
    ledger_path = tmp_path / "ledger.json"
    bb_path = tmp_path / "blackboard.json"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-test")

    def fake_agent_run(agent: Agent) -> int:
        # Distinguish parent vs child by presence of `team` tool
        tool_names = {t["name"] for t in agent.tools}
        assert "blackboard" in tool_names
        if "team" in tool_names:
            _, team_handler, _ = agent._custom_tools["team"]
            res = json.loads(team_handler({
                "action": "fanout",
                "wait_all": True,
                "timeout_s": 10,
                "specs": [{"name": "worker-1", "role": "auditor", "task": "Inspect vuln.cpp"}],
            }, 1))
            assert res["ok"] is True
            assert res["members"][0]["status"] == "done"
            (agent.log_dir / "result.md").write_text("# done\n\nParent finished\n", encoding="utf-8")
            (agent.state_dir / "meta.json").write_text(json.dumps({"status": "done", "turn": 1}), encoding="utf-8")
        else:
            # Child teammate gets bounded settlement enabled so `blackboard` writes work on wrap-up turns
            child_cfg = json.loads((agent.h / "config.json").read_text(encoding="utf-8"))
            assert child_cfg["settlement_enabled"] is True
            assert child_cfg["settlement_max_turns"] == 2
            # Child teammate writes structured JSON report
            reply = (
                "Found unchecked memcpy.\n"
                "```json\n"
                '{"shard_id": "S01", "verified": [{"file": "vuln.cpp", "line": 1, "summary": "Unchecked memcpy"}], '
                '"hypotheses": [], "refuted": [{"summary": "Not a format string"}]}\n'
                "```\n"
            )
            (agent.log_dir / "result.md").write_text(reply, encoding="utf-8")
            (agent.state_dir / "meta.json").write_text(json.dumps({"status": "done", "turn": 2, "cost_usd": 0.002}), encoding="utf-8")
        return 0

    monkeypatch.setattr(Agent, "run", fake_agent_run)
    spec = RunSpec(
        task="Audit repo",
        workdir=ws,
        session_dir=tmp_path / "sess",
        provider_preset="deepseek",
        profile="security",
        enable_team_tool=True,
        enable_extensions=False,
        shared_ledger_path=ledger_path,
        blackboard_path=bb_path,
        features=FeatureConfig(surface_map=False),
    )
    out = _run_local(spec)
    assert out["blackboard_summary"]["findings"] >= 1
    assert out["blackboard_summary"]["refuted"] >= 1

    ldg = PersistentProjectLedger(ledger_path).load()
    assert "S01" in ldg["covered_shards"]
    assert len(ldg["verified"]) == 1
    assert len(ldg["refuted"]) == 1
    assert len(ldg["subagent_runs"]) == 1
    assert ldg["subagent_runs"][0]["sub_id"] == "team:worker-1"


def test_surface_map_reuses_cached_file(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "service.cpp").write_text("void OnRemoteRequest() { memcpy(a, b, n); }\n", encoding="utf-8")
    cache_file = tmp_path / "cache" / "surface_map.json"

    m1 = SurfaceMapModule(ws, storage_dir=tmp_path / "s1", cached_path=cache_file)
    assert cache_file.is_file()
    assert m1.data["total_auditable_files"] == 1

    # Add a second file after cache creation; m2 should reuse the cached map without re-walking
    (ws / "extra.cpp").write_text("int extra() { return 0; }\n", encoding="utf-8")
    m2 = SurfaceMapModule(ws, storage_dir=tmp_path / "s2", cached_path=cache_file)
    assert m2.data["total_auditable_files"] == 1


def test_agent_custom_tool_output_normalization_and_cap(tmp_path: Path) -> None:
    sess = tmp_path / "sess"
    sess.mkdir()
    (sess / "config.json").write_text(json.dumps({"tool_output_max_chars": 8500}), encoding="utf-8")
    ag = Agent(root=sess)
    ag.cfg["tool_output_max_chars"] = 8500

    ag.register_tool(
        {"type": "function", "name": "noisy", "description": "test", "parameters": {"type": "object", "properties": {}}},
        lambda _args, _k: "X" * 20000,
        ToolMeta(name="noisy", read_only=True, allowed_in_settlement=True),
    )
    ag.register_tool(
        {"type": "function", "name": "obj_tool", "description": "test", "parameters": {"type": "object", "properties": {}}},
        lambda _args, _k: {"ok": True, "n": 42},
        ToolMeta(name="obj_tool", read_only=True),
    )
    ag.register_tool(
        {"type": "function", "name": "none_tool", "description": "test", "parameters": {"type": "object", "properties": {}}},
        lambda _args, _k: None,  # type: ignore[arg-type,return-value]
        ToolMeta(name="none_tool", read_only=True),
    )
    capped = ag._exec_custom_tool("noisy", {}, 1)
    assert len(capped) <= 8500
    assert "[truncated " in capped
    assert json.loads(ag._exec_custom_tool("obj_tool", {}, 2)) == {"ok": True, "n": 42}
    assert ag._exec_custom_tool("none_tool", {}, 3) == "none_tool: ok"
    assert ag.tool_registry.is_allowed_in_settlement("noisy") is True
    assert ag.tool_registry.is_allowed_in_settlement("obj_tool") is False
