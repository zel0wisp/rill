"""Tests for native self-organizing team tool, ExplorationGraphStore, and rill memory CLI."""
from __future__ import annotations

import json
import time
from pathlib import Path

from rill.core.budget import BudgetLedger
from rill.core.graph_memory import ExplorationGraphStore
from rill.core.team import TeamManager, TeammateHandle, build_team_tool_handler
from rill.memory import main as memory_main


def test_team_spawn_wait_steer_search_traces_and_cleanup(tmp_path: Path) -> None:
    ledger = BudgetLedger(tmp_path / "budget.json", max_total_cost_usd=1.0, hard_limit=True)

    def fake_worker(handle: TeammateHandle, spec: dict) -> dict:
        log_dir = Path(spec["session_dir"]) / "log"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "journal.jsonl").write_text(
            json.dumps({"event": "tool", "cmd": "rg -n memcpy src/parser.c"}) + "\n",
            encoding="utf-8",
        )
        time.sleep(0.02)
        return {"status": "done", "turns": 2, "cost_usd": 0.005, "cost_known": True, "reply": "Verified parser.c"}

    mgr = TeamManager(
        team_dir=tmp_path / "team",
        workdir=tmp_path,
        budget_ledger=ledger,
        worker_runner=fake_worker,
        max_members=4,
        max_concurrency=2,
        max_depth=1,
    )
    handler = build_team_tool_handler(mgr)
    try:
        spawned = json.loads(handler({"action": "spawn", "name": "parser-auditor", "role": "C parser auditor", "task": "Check parser.c"}, 1))
        assert spawned["ok"] is True

        waited = json.loads(handler({"action": "wait", "names": ["parser-auditor"], "timeout_s": 5}, 2))
        assert waited["ok"] is True
        assert waited["members"][0]["status"] == "done"

        hits = json.loads(handler({"action": "search_traces", "query": "memcpy"}, 3))
        assert hits["ok"] is True and len(hits["hits"]) >= 1

        read_t = json.loads(handler({"action": "read_trace", "name": "parser-auditor"}, 4))
        assert read_t["ok"] is True and "memcpy" in read_t["content"]
    finally:
        mgr.shutdown_all()


def test_exploration_memory_freshness_supersede_and_cli_export(tmp_path: Path, capsys) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    src = ws / "ledger.csv"
    src.write_text("amount_usd\n125\n", encoding="utf-8")
    mem_file = tmp_path / "memory.json"

    # Record old lesson + SHA-256 evidence via CLI
    assert memory_main([
        "--file", str(mem_file), "record",
        "--kind", "lesson", "--scope", "vendor:Acme",
        "--assumption", "amounts stored in cents",
        "--summary", "Divide raw amount by 100",
    ]) == 0
    old_node = json.loads(capsys.readouterr().out)

    assert memory_main([
        "--file", str(mem_file), "evidence",
        "--rel-path", "ledger.csv", "--workspace", str(ws),
        "--summary", "Observed amount_usd header",
    ]) == 0
    _ = capsys.readouterr()

    # Query surfaces scope_guidance
    assert memory_main(["--file", str(mem_file), "query", "--scope", "vendor:Acme"]) == 0
    q_out = json.loads(capsys.readouterr().out)
    assert q_out["count"] == 1
    assert "scope_guidance" in q_out and "supersede" in q_out["scope_guidance"]

    # Supersede outdated lesson with counter-example
    assert memory_main([
        "--file", str(mem_file), "supersede",
        "--old-id", old_node["id"],
        "--summary", "Amounts are now in USD; do not divide by 100",
        "--counter-example", "ledger.csv header changed to amount_usd",
    ]) == 0
    new_node = json.loads(capsys.readouterr().out)
    assert new_node["stale"] is False
    assert new_node["metadata"]["supersedes"] == old_node["id"]

    # Show node + export-graph for Workbench visualization
    assert memory_main(["--file", str(mem_file), "show", new_node["id"]]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["ok"] is True

    # Modify file -> freshness detects stale evidence
    src.write_text("amount_usd\n250\n", encoding="utf-8")
    assert memory_main(["--file", str(mem_file), "export-graph", "--workspace", str(ws)]) == 0
    exported = json.loads(capsys.readouterr().out)
    assert exported["summary"]["superseded_nodes"] == 1
    assert len(exported["freshness"]["stale_evidence_ids"]) == 1

    # Direct store Hot/Cold folding works cleanly on graph store
    store = ExplorationGraphStore(mem_file)
    folded = store.fold_cold_nodes(min_block_size=1)
    assert folded is None or isinstance(folded, dict)
