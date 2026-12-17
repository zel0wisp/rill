"""Proof updates must not make decisions on the user's behalf."""
import json
import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from rill.core.goal import GoalCriterion, GoalStore


@pytest.fixture
def goal(tmp_path):
    (tmp_path / "report.txt").write_text("ready", encoding="utf-8")
    return GoalStore(
        tmp_path / "goal.json", objective="Write a report", scope=["docs"],
        criteria=[GoalCriterion("report", "Report", kind="file_nonempty", path="report.txt")],
    )


@pytest.mark.parametrize("state", ["proposed_revision", "blocked", "needs_clarification"])
@pytest.mark.parametrize("review", [False, True])
def test_proof_keeps_workflow_state_and_reason(goal, tmp_path, state, review):
    if review:
        goal.apply_user_revision(criteria=[GoalCriterion("report", "Human review")])
    if state == "proposed_revision":
        goal.propose_revision(rationale="New format", proposed_objective="Write a memo")
    elif state == "blocked":
        goal.set_blocked("Waiting for source")
    else:
        goal.request_clarification("Which format?", ["PDF or text?"])
    before = goal.load()
    result = goal.prove_criterion(workspace=tmp_path, criterion_id="report", reason="Ready")
    assert result["ok"] and result["goal_status"] == state
    saved = GoalStore(goal.path).load()
    assert saved["criteria"][0]["status"] == ("needs_human" if review else "proved")
    for key in ("status", "status_reason", "version", "objective", "proposed_revision", "clarification_questions"):
        assert saved[key] == before[key]
    if state == "proposed_revision":
        assert goal.confirm_proposed_revision(approve=True)["objective"] == "Write a memo"


@pytest.mark.parametrize("approve", [True, False])
def test_rejection_cannot_be_replayed(goal, approve):
    goal.propose_revision(rationale="Different scope", proposed_scope=["other"])
    goal.confirm_proposed_revision(approve=False, note="Keep scope")
    before = goal.path.read_bytes()
    with pytest.raises(ValueError):
        GoalStore(goal.path).confirm_proposed_revision(approve=approve)
    assert goal.path.read_bytes() == before
    goal.propose_revision(rationale="New request", proposed_objective="Revised report")
    accepted = goal.confirm_proposed_revision(approve=True)
    assert accepted["version"] == 2 and accepted["scope"] == ["docs"]
    with pytest.raises(ValueError):
        goal.confirm_proposed_revision(approve=True)


@pytest.mark.parametrize("action", ["new_proposal", "block", "clarify"])
def test_pending_decision_survives_subsequent_agent_actions(goal, action):
    goal.propose_revision(rationale="Shorter", proposed_objective="Write a memo")
    before = goal.path.read_bytes()
    if action == "new_proposal":
        result = goal.propose_revision(rationale="Instead", proposed_objective="Write an index")
    elif action == "block":
        result = goal.set_blocked("Need data")
    else:
        result = goal.request_clarification("Which source?")
    assert result["ok"] is False
    assert goal.path.read_bytes() == before
    assert goal.summary()["has_pending_proposal"]
    assert goal.confirm_proposed_revision(approve=True)["objective"] == "Write a memo"


def test_stale_proposal_cannot_change_new_version(goal):
    goal.propose_revision(rationale="New format", proposed_objective="Write a memo")
    data = goal.load()
    data["proposed_revision"]["base_version"] = 0
    goal.path.write_text(json.dumps(data), encoding="utf-8")
    before = goal.path.read_bytes()
    assert not goal.summary()["has_pending_proposal"]
    with pytest.raises(ValueError):
        goal.confirm_proposed_revision(approve=True)
    assert goal.path.read_bytes() == before


@pytest.mark.parametrize("old_status", ["satisfied", "partial"])
def test_reopen_legacy_record_with_pending_review(goal, old_status):
    goal.propose_revision(rationale="Shorter", proposed_objective="Write a memo")
    data = goal.load()
    data.update(status=old_status, status_reason="old proof result")
    goal.path.write_text(json.dumps(data), encoding="utf-8")
    before = goal.path.read_bytes()
    reopened = GoalStore(goal.path)
    assert reopened.summary()["has_pending_proposal"]
    assert reopened.load()["status_reason"] == "Shorter"
    assert goal.path.read_bytes() == before
    assert reopened.confirm_proposed_revision(approve=True)["version"] == 2


def test_concurrent_review_only_commits_one_decision(goal):
    goal.propose_revision(rationale="Shorter", proposed_objective="Write a memo")
    barrier = Barrier(2)

    def decide(approve):
        other = GoalStore(goal.path)
        barrier.wait(timeout=5)
        try:
            other.confirm_proposed_revision(approve=approve)
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(decide, [True, False])) == 1
    saved = goal.load()
    if saved["version"] == 1:
        assert saved["proposed_revision"]["status"] == "rejected"
    else:
        assert saved["version"] == 2 and saved["proposed_revision"] is None


def _review_from_process(path, barrier, approve, results):
    store = GoalStore(path)
    barrier.wait(timeout=20)
    try:
        store.confirm_proposed_revision(approve=approve)
        results.put(approve)
    except ValueError:
        results.put(None)


def test_only_one_process_can_decide(goal):
    goal.propose_revision(rationale="Shorter", proposed_objective="Write a memo")
    ctx = multiprocessing.get_context("spawn")
    barrier, results = ctx.Barrier(2), ctx.Queue()
    workers = [ctx.Process(target=_review_from_process, args=(goal.path, barrier, approve, results))
               for approve in (False, True)]
    for worker in workers:
        worker.start()
    try:
        decisions = [results.get(timeout=30) for _ in workers]
        assert decisions.count(None) == 1
        saved = goal.load()
        if True in decisions:
            assert saved["version"] == 2 and saved["objective"] == "Write a memo"
        else:
            assert saved["version"] == 1 and saved["proposed_revision"]["status"] == "rejected"
    finally:
        for worker in workers:
            worker.join(timeout=5)
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=5)
        results.close()
    assert all(worker.exitcode == 0 for worker in workers)
