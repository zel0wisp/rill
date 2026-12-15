"""Tests for atomic BudgetLedger, bounded dual-semantic Settlement, 4-state Verifier, and 3-state Outcome."""
from __future__ import annotations

from pathlib import Path

from rill.core.budget import BudgetLedger
from rill.core.outcome import AcceptanceCheck, evaluate_deliverables
from rill.core.settlement import SettlementConfig, SettlementTracker, build_settlement_prompt
from rill.core.tool_meta import ToolMeta, ToolRegistry
from rill.policies.verifier import IndependentVerifierModule, _extract_json


def test_budget_ledger_atomic_accounting_and_unknown_pricing(tmp_path: Path) -> None:
    ledger = BudgetLedger(tmp_path / "budget.json", max_total_cost_usd=0.10, hard_limit=True)
    resv = ledger.reserve("team", estimated_usd=0.04, actor="worker-1")
    assert resv.ok is True and resv.reservation_id
    ledger.settle("team", actual_usd=0.03, cost_known=True, reservation_id=resv.reservation_id, actor="worker-1", model="deepseek")
    ledger.settle("verifier", actual_usd=0.005, cost_known=True, actor="verifier", model="deepseek")

    s = ledger.summary()
    assert s["cost_known"] is True
    assert abs(s["settled_usd"] - 0.035) < 1e-6
    assert abs(s["by_category"]["team"] - 0.03) < 1e-6
    assert abs(s["by_category"]["verifier"] - 0.005) < 1e-6

    # Hard cap rejects reservation that exceeds ceiling
    resv2 = ledger.reserve("team", estimated_usd=0.09, actor="worker-2")
    assert resv2.ok is False

    # Unknown pricing marks cost_known=False honestly
    ledger.settle("parent", actual_usd=None, cost_known=False, actor="parent", model="unknown-custom")
    s2 = ledger.summary()
    assert s2["cost_known"] is False
    assert s2["unknown_pricing_calls"] == 1


def test_bounded_dual_semantic_settlement_filters_tools_and_early_exits() -> None:
    reg = ToolRegistry()
    reg.register(ToolMeta(name="bash", writes_state=True, allowed_in_settlement=True))
    reg.register(ToolMeta(name="goal", writes_state=True, allowed_in_settlement=True))
    reg.register(ToolMeta(name="team", can_spawn=True, allowed_in_settlement=False))

    assert reg.is_allowed_in_settlement("goal") is True
    assert reg.is_allowed_in_settlement("team") is False

    tracker = SettlementTracker(SettlementConfig(max_turns=4, stop_on_no_write=True, reason="task_deadline"))
    tracker.start()
    notice = build_settlement_prompt("task_deadline", turns_remaining=tracker.turns_remaining)
    assert "overall task deadline" in notice.lower()

    # First turn with write continues; second turn with zero new writes triggers early exit
    assert tracker.record_turn(writes_in_turn=1, had_tool_calls=True) is None
    assert tracker.should_continue() is True
    exit_reason = tracker.record_turn(writes_in_turn=0, had_tool_calls=True)
    assert exit_reason == "settlement_no_new_write"
    assert tracker.should_continue() is False

    # Distinct per_run_budget semantics
    msg2 = build_settlement_prompt("per_run_budget", turns_remaining=2)
    assert "per-run budget" in msg2.lower() and "subsequent wave" in msg2.lower()


def test_verifier_four_state_and_resilient_json_extraction(tmp_path: Path) -> None:
    assert _extract_json('{"approved": true, "objections": []}') == {"approved": True, "objections": []}
    fenced = 'Checked `if (n > 0) { return; }`.\n```json\n{"approved": false, "objections": ["guard exists"]}\n```'
    assert _extract_json(fenced) == {"approved": False, "objections": ["guard exists"]}
    mixed = 'Note: struct { int x; }; verdict: {"approved": true, "objections": []}'
    assert _extract_json(mixed) == {"approved": True, "objections": []}
    assert _extract_json("broken { not valid json }") is None

    # Missing credentials returns honest not_run (never approved=True)
    ver = IndependentVerifierModule(tmp_path)
    res = ver.verify("Audit repo", "Found issue", cfg={"model": "", "api_base": "", "api_key_env": ""})
    assert res["status"] == "not_run"
    assert res["approved"] is None


def test_deliverable_acceptance_three_states(tmp_path: Path) -> None:
    # Pure Q&A with no checks -> needs_human
    qa = evaluate_deliverables(tmp_path, [])
    assert qa.status == "needs_human"

    # Missing file -> failed
    check = AcceptanceCheck("C1", kind="json_schema", path="out.json", required_keys=("findings",), nonempty_list_keys=("findings",))
    assert evaluate_deliverables(tmp_path, [check]).status == "failed"

    # Empty list -> failed
    (tmp_path / "out.json").write_text('{"findings": []}', encoding="utf-8")
    assert evaluate_deliverables(tmp_path, [check]).status == "failed"

    # Valid populated deliverable -> passed
    (tmp_path / "out.json").write_text('{"findings": [{"id": "F1"}]}', encoding="utf-8")
    assert evaluate_deliverables(tmp_path, [check]).status == "passed"
