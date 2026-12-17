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
        pid = goal.propose_revision(rationale="New format", proposed_objective="Write a memo")["proposal_id"]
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
        assert goal.confirm_proposed_revision(proposal_id=pid, approve=True)["objective"] == "Write a memo"


@pytest.mark.parametrize("approve", [True, False])
def test_rejection_cannot_be_replayed(goal, approve):
    pid = goal.propose_revision(rationale="Different scope", proposed_scope=["other"])["proposal_id"]
    goal.confirm_proposed_revision(proposal_id=pid, approve=False, note="Keep scope")
    before = goal.path.read_bytes()
    with pytest.raises(ValueError):
        GoalStore(goal.path).confirm_proposed_revision(proposal_id=pid, approve=approve)
    assert goal.path.read_bytes() == before
    pid = goal.propose_revision(rationale="New request", proposed_objective="Revised report")["proposal_id"]
    accepted = goal.confirm_proposed_revision(proposal_id=pid, approve=True)
    assert accepted["version"] == 2 and accepted["scope"] == ["docs"]
    with pytest.raises(ValueError):
        goal.confirm_proposed_revision(proposal_id=pid, approve=True)


@pytest.mark.parametrize("action", ["new_proposal", "block", "clarify"])
def test_pending_decision_survives_subsequent_agent_actions(goal, action):
    pid = goal.propose_revision(rationale="Shorter", proposed_objective="Write a memo")["proposal_id"]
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
    assert goal.confirm_proposed_revision(proposal_id=pid, approve=True)["objective"] == "Write a memo"


def test_stale_proposal_cannot_change_new_version(goal):
    pid = goal.propose_revision(rationale="New format", proposed_objective="Write a memo")["proposal_id"]
    data = goal.load()
    data["proposed_revision"]["base_version"] = 0
    goal.path.write_text(json.dumps(data), encoding="utf-8")
    before = goal.path.read_bytes()
    assert not goal.summary()["has_pending_proposal"]
    with pytest.raises(ValueError):
        goal.confirm_proposed_revision(proposal_id=pid, approve=True)
    assert goal.path.read_bytes() == before


@pytest.mark.parametrize("old_status", ["satisfied", "partial"])
def test_reopen_legacy_record_with_pending_review(goal, old_status):
    goal.propose_revision(rationale="Shorter", proposed_objective="Write a memo")
    data = goal.load()
    del data["proposed_revision"]["proposal_id"]
    data.update(status=old_status, status_reason="old proof result")
    goal.path.write_text(json.dumps(data), encoding="utf-8")
    before = goal.path.read_bytes()
    reopened = GoalStore(goal.path)
    pid = reopened.load()["proposed_revision"]["proposal_id"]
    assert pid == GoalStore(goal.path).load()["proposed_revision"]["proposal_id"]
    assert reopened.summary()["has_pending_proposal"]
    assert reopened.load()["status_reason"] == "Shorter"
    assert goal.path.read_bytes() == before
    assert reopened.confirm_proposed_revision(proposal_id=pid, approve=True)["version"] == 2


def test_concurrent_review_only_commits_one_decision(goal):
    pid = goal.propose_revision(rationale="Shorter", proposed_objective="Write a memo")["proposal_id"]
    barrier = Barrier(2)

    def decide(approve):
        other = GoalStore(goal.path)
        barrier.wait(timeout=5)
        try:
            other.confirm_proposed_revision(proposal_id=pid, approve=approve)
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


def _review_from_process(path, pid, barrier, approve, results):
    store = GoalStore(path)
    barrier.wait(timeout=20)
    try:
        store.confirm_proposed_revision(proposal_id=pid, approve=approve)
        results.put(approve)
    except ValueError:
        results.put(None)


def test_only_one_process_can_decide(goal):
    pid = goal.propose_revision(rationale="Shorter", proposed_objective="Write a memo")["proposal_id"]
    ctx = multiprocessing.get_context("spawn")
    barrier, results = ctx.Barrier(2), ctx.Queue()
    workers = [ctx.Process(target=_review_from_process, args=(goal.path, pid, barrier, approve, results))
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

@pytest.mark.parametrize("approve", [False, True])
def test_stale_tab_cannot_review_another_proposal_on_same_version(goal, approve):
    old = goal.propose_revision(rationale="Revise", proposed_objective="Memo")["proposal_id"]
    goal.confirm_proposed_revision(proposal_id=old, approve=False)
    new = goal.propose_revision(rationale="Revise", proposed_objective="Memo")["proposal_id"]
    assert old != new
    before = goal.path.read_bytes()
    with pytest.raises(ValueError):
        goal.confirm_proposed_revision(proposal_id=old, approve=approve)
    assert before == goal.path.read_bytes()
    assert goal.confirm_proposed_revision(proposal_id=new, approve=True)["objective"] == "Memo"

@pytest.mark.parametrize("state", ["blocked", "needs_clarification"])
def test_legacy_pending_request_is_not_replaceable(goal, state):
    goal.propose_revision(rationale="First", proposed_objective="Draft A")
    data = goal.load()
    data["status"] = state
    del data["proposed_revision"]["proposal_id"]
    goal.path.write_text(json.dumps(data), encoding="utf-8")
    before = goal.path.read_bytes()
    assert not goal.propose_revision(rationale="Second", proposed_objective="Draft B")["ok"]
    assert goal.summary()["has_pending_proposal"]
    assert goal.path.read_bytes() == before
