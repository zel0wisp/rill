"""Tests for versioned GoalStore, runtime proof gate, revision consistency, and proposals."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from rill.core.goal import GoalCriterion, GoalStore, build_goal_tool_handler, goal_tool_spec


def test_failed_recheck_revokes_completion_and_clears_stale_proof(tmp_path: Path) -> None:
    report = tmp_path / "summary.json"
    report.write_text('{"rows": []}', encoding="utf-8")
    crit = GoalCriterion("rows", "Report rows", kind="json_schema", path="summary.json", required_keys=["rows"])
    store = GoalStore(tmp_path / "goal.json", objective="Generate summary", criteria=[crit])

    assert store.prove_criterion(workspace=tmp_path, criterion_id="rows", reason="checked", evidence_id="ev1")["goal_status"] == "satisfied"

    report.write_text("{}", encoding="utf-8")
    res = store.prove_criterion(workspace=tmp_path, criterion_id="rows", reason="recheck")
    assert res["ok"] is False
    assert res["goal_status"] == "active"

    saved = GoalStore(store.path).load()
    assert saved["status"] == "active"
    assert saved["criteria"][0]["status"] == "failed"
    assert saved["criteria"][0]["verified_by_runtime"] is False
    assert saved["criteria"][0]["proved_at_version"] is None
    assert saved["criteria"][0]["evidence_ids"] == []

    # Repairing re-proves cleanly
    report.write_text('{"rows": [1]}', encoding="utf-8")
    res2 = store.prove_criterion(workspace=tmp_path, criterion_id="rows", reason="repaired", evidence_id="ev2")
    assert res2["ok"] is True
    assert res2["goal_status"] == "satisfied"
    assert store.load()["criteria"][0]["evidence_ids"] == ["ev2"]


def test_failed_recheck_revokes_partial_but_preserves_explicit_block(tmp_path: Path) -> None:
    report = tmp_path / "summary.json"
    report.write_text('{"rows": [1]}', encoding="utf-8")
    rows = GoalCriterion("rows", "Report rows", kind="json_schema", path="summary.json", required_keys=["rows"])
    review = GoalCriterion("review", "Human review")
    store = GoalStore(tmp_path / "goal.json", objective="Audit", criteria=[rows, review])

    store.prove_criterion(workspace=tmp_path, criterion_id="rows", reason="ok")
    assert store.prove_criterion(workspace=tmp_path, criterion_id="review", reason="ready")["goal_status"] == "partial"

    report.unlink()
    assert store.prove_criterion(workspace=tmp_path, criterion_id="rows", reason="recheck")["goal_status"] == "active"

    # Explicit blocked workflow state is never overwritten by a failed recheck
    store.set_blocked("waiting for missing upstream dataset")
    res = store.prove_criterion(workspace=tmp_path, criterion_id="rows", reason="recheck")
    assert res["goal_status"] == "blocked"
    assert store.summary()["status_reason"] == "waiting for missing upstream dataset"


def test_stricter_revision_and_copied_criterion_invalidate_old_proof(tmp_path: Path) -> None:
    report = tmp_path / "summary.json"
    report.write_text('{"rows": []}', encoding="utf-8")
    memo = tmp_path / "memo.txt"
    memo.write_text("ok", encoding="utf-8")
    rows = GoalCriterion("rows", "Report rows", kind="json_schema", path="summary.json", required_keys=["rows"])
    memo_crit = GoalCriterion("memo", "Memo", kind="file_nonempty", path="memo.txt")
    store = GoalStore(tmp_path / "goal.json", objective="Report", criteria=[rows])

    store.prove_criterion(workspace=tmp_path, criterion_id="rows", reason="initial", evidence_id="ev1")

    # 1. Tightening nonempty_list_keys invalidates old proof
    store.apply_user_revision(criteria=[replace(rows, nonempty_list_keys=["rows"]), memo_crit])
    assert store.prove_criterion(workspace=tmp_path, criterion_id="memo", reason="ok")["goal_status"] == "active"
    assert store.load()["criteria"][0]["status"] == "pending"
    assert store.prove_criterion(workspace=tmp_path, criterion_id="rows", reason="check")["ok"] is False

    # 2. Editing a copied saved GoalCriterion cannot smuggle status="proved"
    report.write_text('{"rows": [1]}', encoding="utf-8")
    store.prove_criterion(workspace=tmp_path, criterion_id="rows", reason="fixed")
    saved_copy = GoalCriterion(**store.load()["criteria"][0])
    store.apply_user_revision(criteria=[replace(saved_copy, min_bytes=500)])
    assert store.load()["criteria"][0]["status"] == "pending"

    # 3. Unchanged definition preserves its proof
    store.apply_user_revision(criteria=[rows])
    store.prove_criterion(workspace=tmp_path, criterion_id="rows", reason="ok")
    prev = store.load()["criteria"][0]
    revised = store.apply_user_revision(criteria=[rows])
    assert revised["criteria"][0] == prev


def test_proposed_revision_requires_user_confirmation_and_block_guidance(tmp_path: Path) -> None:
    store = GoalStore(tmp_path / "goal.json", objective="Audit module A", scope=["src/a/"])
    handler = build_goal_tool_handler(store, tmp_path)

    # Agent proposes revision — effective version stays v1 until user confirms
    out = handler({
        "action": "propose_revision",
        "reason": "shared parser lives in src/b/",
        "proposed_scope": ["src/a/", "src/b/"],
    }, 1)
    assert '"effective_version": 1' in out
    assert store.summary()["has_pending_proposal"] is True

    # User approves -> version bumps to v2 with updated scope
    pid = store.load()["proposed_revision"]["proposal_id"]
    store.confirm_proposed_revision(proposal_id=pid, approve=True)
    d = store.load()
    assert d["version"] == 2
    assert d["scope"] == ["src/a/", "src/b/"]

    anchor = store.render_prompt_anchor()
    assert "goal(action='block'" in anchor
    assert "infeasible" in goal_tool_spec()["description"].lower()
