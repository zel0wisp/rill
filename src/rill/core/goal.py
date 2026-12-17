"""First-class versioned Runtime Goal Object + Native `goal` Structured Tool (L1 Core Mechanism).

Implements "目标稳定，方法自由" (Stable Goal, Free Method):
  - User-owned & versioned (`goal.json`): separates user intent, constraints, authorized scope,
    and verifiable success criteria from the agent's mutable plan/todos.
  - Only user revisions (or user confirmation of an agent's `proposed_revision`) may mutate
    the effective goal.
  - Native `goal` tool (`status | prove | propose_revision | block | clarify`) enforces an
    unbypassable runtime evidence gate: `prove` runs real workspace checks via
    `evaluate_deliverables` before marking a criterion proved.
  - Allowed during bounded `Settlement` (`allowed_in_settlement=True`) so deliverables can be
    proved during wrap-up while exploration/spawning tools are disabled.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from rill.core.events import _cross_process_file_lock as _goal_write_lock
from rill.core.outcome import AcceptanceCheck, evaluate_deliverables
from rill.core.tool_meta import ToolMeta

GOAL_STATUSES = (
    "active",
    "satisfied",
    "blocked",
    "needs_clarification",
    "proposed_revision",
    "partial",
)


@dataclass(frozen=True)
class GoalConstraint:
    id: str
    kind: str  # "allow" | "deny"
    rule: str


@dataclass
class GoalCriterion:
    id: str
    description: str
    kind: str = "human_review"  # "file_nonempty" | "json_valid" | "json_schema" | "junit_passed" | "human_review"
    path: str | None = None
    required_keys: list[str] = field(default_factory=list)
    nonempty_list_keys: list[str] = field(default_factory=list)
    min_bytes: int = 1
    status: str = "pending"  # "pending" | "proved" | "failed" | "needs_human"
    evidence_ids: list[str] = field(default_factory=list)
    proof_reason: str = ""
    proved_at_version: int | None = None
    verified_by_runtime: bool = False
    min_items: int = 0

    def to_acceptance_check(self) -> AcceptanceCheck:
        return AcceptanceCheck(
            check_id=self.id,
            kind=self.kind,
            path=self.path,
            required_keys=tuple(self.required_keys),
            min_bytes=self.min_bytes,
            min_items=self.min_items,
            nonempty_list_keys=tuple(self.nonempty_list_keys),
            description=self.description,
        )


def _criterion_definition(record: dict[str, Any]) -> GoalCriterion:
    """Read the same requirements for proof reuse and evaluation, without proof state."""
    return GoalCriterion(
        id=record["id"],
        description=record.get("description", ""),
        kind=record.get("kind", "human_review"),
        path=record.get("path"),
        required_keys=list(record.get("required_keys") or []),
        nonempty_list_keys=list(record.get("nonempty_list_keys") or []),
        min_bytes=int(record.get("min_bytes", 1)),
        min_items=int(record.get("min_items", 0)),
    )


def goal_tool_spec() -> dict[str, Any]:
    """Static JSON schema for the native `goal` tool (never mutated between turns to preserve Prompt Cache)."""
    return {
        "type": "function",
        "name": "goal",
        "description": (
            "Inspect or update runtime goal verification state. The user owns the goal; you may check status, "
            "prove criteria with concrete workspace evidence, propose a revision for user confirmation, "
            "or mark the goal blocked (when required inputs/conditions are objectively infeasible) / needs_clarification."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "prove", "propose_revision", "block", "clarify"],
                    "description": "Operation to perform on the runtime goal.",
                },
                "criterion_id": {
                    "type": "string",
                    "description": "Required for action='prove': ID of the goal criterion being proved.",
                },
                "evidence_id": {
                    "type": "string",
                    "description": "Optional evidence/file identifier supporting action='prove'.",
                },
                "reason": {
                    "type": "string",
                    "description": "Concise factual justification (required for prove, propose_revision, block, clarify).",
                },
                "proposed_objective": {
                    "type": "string",
                    "description": "Optional revised objective text (only for action='propose_revision').",
                },
                "proposed_scope": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional revised authorized scope entries (only for action='propose_revision').",
                },
                "questions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Clarification questions for the user (for action='clarify').",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    }


def goal_tool_meta() -> ToolMeta:
    return ToolMeta(
        name="goal",
        read_only=False,
        can_spawn=False,
        writes_state=True,
        timeout_class="short",
        consumes_budget=False,
        allowed_in_settlement=True,
    )


def _pending_revision(data: dict[str, Any]) -> dict[str, Any] | None:
    prop = data.get("proposed_revision")
    if (isinstance(prop, dict) and prop.get("status") == "pending_user_confirmation"
            and prop.get("base_version") == data["version"]):
        return prop
    return None


def _review_in_progress(data: dict[str, Any]) -> dict[str, Any] | None:
    """Agent actions cannot replace the proposal currently shown for a user decision."""
    if _pending_revision(data) is not None:
        return {
            "ok": False,
            "goal_status": data["status"],
            "error": "A goal revision is awaiting a user decision. Wait for approval or rejection.",
        }
    return None


class GoalStore:
    """Thread-safe, atomic file-backed versioned runtime Goal store."""

    _locks_guard = threading.Lock()
    _path_locks: dict[str, threading.Lock] = {}

    def __init__(
        self,
        path: Path,
        *,
        objective: str | None = None,
        constraints: list[GoalConstraint] | None = None,
        scope: list[str] | None = None,
        criteria: list[GoalCriterion] | None = None,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = self._get_lock(self.path)
        self._write_lock_path = self.path.with_name(self.path.name + ".lock")
        if self.path.exists():
            return
        with self._lock, _goal_write_lock(self._write_lock_path):
            if not self.path.exists():
                now_ts = round(time.time(), 3)
                initial_criteria = [asdict(c) for c in (criteria or [])]
                data = {
                    "goal_id": f"goal-{uuid.uuid4().hex[:8]}",
                    "version": 1,
                    "status": "active",
                    "status_reason": "",
                    "objective": objective or "",
                    "constraints": [asdict(c) for c in (constraints or [])],
                    "scope": list(scope or []),
                    "criteria": initial_criteria,
                    "proposed_revision": None,
                    "clarification_questions": [],
                    "revisions": [
                        {
                            "version": 1,
                            "ts": now_ts,
                            "actor": "user",
                            "note": "initial goal",
                            "objective": objective or "",
                            "criteria_ids": [c["id"] for c in initial_criteria],
                        }
                    ],
                    "drift_events": [],
                    "updated_at": now_ts,
                }
                self._write(data)

    @classmethod
    def _get_lock(cls, path: Path) -> threading.Lock:
        key = str(path.resolve())
        with cls._locks_guard:
            if key not in cls._path_locks:
                cls._path_locks[key] = threading.Lock()
            return cls._path_locks[key]

    def _read(self) -> dict[str, Any]:
        data = json.loads(self.path.read_text(encoding="utf-8"))
        # Older versions could persist a derived proof status over a pending review.
        # Restore the decision in memory without writing on a read-only operation.
        prop = _pending_revision(data)
        if prop is not None and not prop.get("proposal_id"):
            # Stable across reloads and processes without rewriting legacy records on read.
            key = json.dumps([data["goal_id"], prop], sort_keys=True)
            prop["proposal_id"] = uuid.uuid5(uuid.NAMESPACE_URL, key).hex
        if prop is not None and data.get("status") in ("satisfied", "partial"):
            data["status"] = "proposed_revision"
            data["status_reason"] = prop.get("rationale", "")
        return data

    def _write(self, data: dict[str, Any]) -> None:
        data["updated_at"] = round(time.time(), 3)
        tmp = self.path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def load(self) -> dict[str, Any]:
        with self._lock:
            return self._read()

    @contextmanager
    def locked_snapshot(self):
        """Keep goal writers out until a delivery decision commits."""
        with self._lock, _goal_write_lock(self._write_lock_path):
            yield self._read()

    # ---- User-owned revisions (ONLY user edits / confirmations mutate effective goal) ----

    def apply_user_revision(
        self,
        *,
        objective: str | None = None,
        constraints: list[GoalConstraint] | None = None,
        scope: list[str] | None = None,
        criteria: list[GoalCriterion] | None = None,
        cancel_criteria_ids: list[str] | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        with self._lock, _goal_write_lock(self._write_lock_path):
            data = self._read()
            return self._apply_revision_locked(
                data, objective=objective, constraints=constraints, scope=scope,
                criteria=criteria, cancel_criteria_ids=cancel_criteria_ids, note=note,
            )

    def _apply_revision_locked(
        self,
        data: dict[str, Any],
        *,
        objective: str | None,
        scope: list[str] | None,
        note: str,
        constraints: list[GoalConstraint] | None = None,
        criteria: list[GoalCriterion] | None = None,
        cancel_criteria_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Apply one user decision to the same snapshot checked under the writer lock."""
        old_obj = data.get("objective", "")
        new_ver = int(data.get("version", 1)) + 1

        if objective is not None:
            data["objective"] = objective
        if constraints is not None:
            data["constraints"] = [asdict(c) for c in constraints]
        if scope is not None:
            data["scope"] = list(scope)

        cur_criteria: list[dict[str, Any]] = list(data.get("criteria") or [])
        removed_ids: list[str] = []
        if cancel_criteria_ids:
            cancel_set = set(cancel_criteria_ids)
            removed_ids = [c["id"] for c in cur_criteria if c.get("id") in cancel_set]
            cur_criteria = [c for c in cur_criteria if c.get("id") not in cancel_set]
        if criteria is not None:
            # Preserve proved status ONLY for unchanged criteria that remain in the revised set
            old_by_id = {c["id"]: c for c in cur_criteria}
            next_list: list[dict[str, Any]] = []
            for nc in criteria:
                # A caller may have edited a copy of a previously proved criterion.
                definition = _criterion_definition(asdict(nc))
                prev = old_by_id.get(nc.id)
                if (
                    prev
                    and prev.get("status") == "proved"
                    and _criterion_definition(prev) == definition
                ):
                    next_list.append(prev)
                else:
                    next_list.append(asdict(definition))
            cur_criteria = next_list

        data["criteria"] = cur_criteria
        data["version"] = new_ver
        data["status"] = "active"
        data["status_reason"] = note or "user revised goal"
        data["proposed_revision"] = None
        data["clarification_questions"] = []
        data.setdefault("revisions", []).append({
            "version": new_ver,
            "ts": round(time.time(), 3),
            "actor": "user",
            "note": note,
            "old_objective": old_obj,
            "new_objective": data["objective"],
            "removed_criteria": removed_ids,
            "criteria_ids": [c["id"] for c in cur_criteria],
        })
        self._write(data)
        return data

    def confirm_proposed_revision(self, *, proposal_id: str, approve: bool, note: str = "") -> dict[str, Any]:
        with self._lock, _goal_write_lock(self._write_lock_path):
            data = self._read()
            prop = _pending_revision(data)
            if prop is None:
                raise ValueError("no pending proposed_revision to confirm")
            if prop["proposal_id"] != proposal_id:
                raise ValueError("目标提案已更新，请刷新后重新核对。")
            if not approve:
                prop["status"] = "rejected"
                prop["user_note"] = note
                # Older records can carry a separate block or question alongside the proposal.
                if data["status"] == "proposed_revision":
                    data["status"] = "active"
                    data["status_reason"] = note or "user rejected proposed revision"
                data["proposed_revision"] = prop
                self._write(data)
                return data

            prop_obj = prop.get("proposed_objective")
            prop_scope = prop.get("proposed_scope")
            return self._apply_revision_locked(
                data,
                objective=prop_obj if isinstance(prop_obj, str) and prop_obj.strip() else None,
                scope=prop_scope if isinstance(prop_scope, list) and prop_scope else None,
                note=note or f"user approved agent proposed_revision: {prop.get('rationale', '')}",
            )

    # ---- Agent-side operations (cannot overwrite user goal directly) ----

    def prove_criterion(
        self,
        *,
        workspace: Path,
        criterion_id: str,
        reason: str,
        evidence_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock, _goal_write_lock(self._write_lock_path):
            data = self._read()
            criteria = data.get("criteria") or []
            target = next((c for c in criteria if c.get("id") == criterion_id), None)
            if target is None:
                data.setdefault("drift_events", []).append({
                    "ts": round(time.time(), 3),
                    "kind": "unknown_criterion_prove",
                    "detail": f"attempted to prove undeclared criterion_id={criterion_id!r}",
                })
                self._write(data)
                return {"ok": False, "error": f"unknown criterion_id {criterion_id!r}", "goal_status": data["status"]}

            crit_obj = _criterion_definition(target)
            acc = evaluate_deliverables(workspace, [crit_obj.to_acceptance_check()])

            if crit_obj.kind == "human_review":
                target["status"] = "needs_human"
                target["verified_by_runtime"] = False
            elif acc.status == "passed":
                target["status"] = "proved"
                target["verified_by_runtime"] = True
            else:
                target["status"] = "failed"
                target["verified_by_runtime"] = False
                target["proved_at_version"] = None
                target["evidence_ids"] = []
                target["proof_reason"] = acc.checks[0].get("detail", acc.summary) if acc.checks else acc.summary
                # Revoke derived completion without overwriting explicit workflow states.
                if data["status"] in ("satisfied", "partial"):
                    data["status"] = "active"
                    data["status_reason"] = f"criterion {criterion_id} failed recheck"
                self._write(data)
                return {
                    "ok": False,
                    "criterion_id": criterion_id,
                    "criterion_status": "failed",
                    "runtime_check": acc.to_dict(),
                    "goal_status": data["status"],
                }

            ev_list = list(target.get("evidence_ids") or [])
            if evidence_id and evidence_id not in ev_list:
                ev_list.append(evidence_id)
            target["evidence_ids"] = ev_list
            target["proof_reason"] = reason
            target["proved_at_version"] = int(data.get("version", 1))

            # Evidence can change progress, but it cannot resolve a user decision or a block.
            if data["status"] in ("active", "partial", "satisfied"):
                statuses = [c.get("status") for c in criteria]
                if criteria and all(s == "proved" for s in statuses):
                    data["status"] = "satisfied"
                    data["status_reason"] = "all machine-checkable criteria proved"
                elif criteria and all(s in ("proved", "needs_human") for s in statuses):
                    data["status"] = "partial"
                    data["status_reason"] = "remaining criteria require human review"
            self._write(data)
            return {
                "ok": True,
                "criterion_id": criterion_id,
                "criterion_status": target["status"],
                "verified_by_runtime": target["verified_by_runtime"],
                "goal_status": data["status"],
            }

    def propose_revision(
        self,
        *,
        rationale: str,
        proposed_objective: str | None = None,
        proposed_scope: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._lock, _goal_write_lock(self._write_lock_path):
            data = self._read()
            if pending := _review_in_progress(data):
                return pending
            data["proposed_revision"] = {
                "proposal_id": uuid.uuid4().hex,
                "proposed_by": "agent",
                "base_version": int(data.get("version", 1)),
                "ts": round(time.time(), 3),
                "rationale": rationale,
                "proposed_objective": proposed_objective,
                "proposed_scope": proposed_scope,
                "status": "pending_user_confirmation",
            }
            data["status"] = "proposed_revision"
            data["status_reason"] = rationale
            self._write(data)
            return {
                "ok": True,
                "goal_status": "proposed_revision",
                "effective_version": data["version"],
                "proposal_id": data["proposed_revision"]["proposal_id"],
                "note": "Effective goal unchanged until user confirms the proposed revision.",
            }

    def set_blocked(self, reason: str) -> dict[str, Any]:
        with self._lock, _goal_write_lock(self._write_lock_path):
            data = self._read()
            if pending := _review_in_progress(data):
                return pending
            data["status"] = "blocked"
            data["status_reason"] = reason
            self._write(data)
            return {"ok": True, "goal_status": "blocked", "reason": reason}

    def request_clarification(self, reason: str, questions: list[str] | None = None) -> dict[str, Any]:
        with self._lock, _goal_write_lock(self._write_lock_path):
            data = self._read()
            if pending := _review_in_progress(data):
                return pending
            data["status"] = "needs_clarification"
            data["status_reason"] = reason
            data["clarification_questions"] = list(questions or [])
            self._write(data)
            return {
                "ok": True,
                "goal_status": "needs_clarification",
                "reason": reason,
                "questions": data["clarification_questions"],
            }

    def record_drift(self, kind: str, detail: str) -> None:
        with self._lock, _goal_write_lock(self._write_lock_path):
            data = self._read()
            data.setdefault("drift_events", []).append({
                "ts": round(time.time(), 3),
                "kind": kind,
                "detail": detail,
            })
            self._write(data)

    def render_prompt_anchor(self) -> str:
        """Render the authoritative latest version of user goal/constraints/scope/criteria."""
        d = self.load()
        lines = [
            f"[Authoritative User Goal | {d.get('goal_id')} | v{d.get('version')} | status={d.get('status')}]",
            f"Objective: {d.get('objective')}",
        ]
        if d.get("scope"):
            lines.append("Authorized Scope: " + ", ".join(str(x) for x in d["scope"]))
        if d.get("constraints"):
            lines.append("Constraints:")
            for c in d["constraints"]:
                lines.append(f"  - [{c.get('kind', 'deny').upper()}] {c.get('rule')}")
        if d.get("criteria"):
            lines.append("Success Criteria (use the native `goal` tool with action='prove' as each is met):")
            for c in d["criteria"]:
                p = f" ({c['path']})" if c.get("path") else ""
                lines.append(f"  - [{c.get('status', 'pending')}] {c.get('id')}: {c.get('description')}{p}")
        lines.append(
            "Note: This versioned goal supersedes any older handoff summary. "
            "If required inputs or criteria are objectively infeasible, call `goal(action='block', reason=...)` before finishing "
            "(never fabricate outputs); for scope changes or ambiguity, call `goal(action='propose_revision'|'clarify')`."
        )
        return "\n".join(lines)

    def summary(self) -> dict[str, Any]:
        d = self.load()
        criteria = d.get("criteria") or []
        return {
            "goal_id": d.get("goal_id"),
            "version": d.get("version"),
            "status": d.get("status"),
            "status_reason": d.get("status_reason"),
            "criteria_total": len(criteria),
            "criteria_proved": sum(1 for c in criteria if c.get("status") == "proved"),
            "criteria_failed": sum(1 for c in criteria if c.get("status") == "failed"),
            "criteria_pending": sum(1 for c in criteria if c.get("status") == "pending"),
            "criteria_needs_human": sum(1 for c in criteria if c.get("status") == "needs_human"),
            "revisions_count": len(d.get("revisions") or []),
            "has_pending_proposal": _pending_revision(d) is not None,
            "drift_events_count": len(d.get("drift_events") or []),
        }


def build_goal_tool_handler(goal_store: GoalStore, workspace: Path) -> Callable[[dict[str, Any], int], str]:
    """Create the native `goal` tool handler bound to a GoalStore and workspace."""

    def _handle(args: dict[str, Any], _k: int) -> str:
        action = str(args.get("action") or "").strip().lower()
        if action == "status":
            return json.dumps(goal_store.load(), indent=2, ensure_ascii=False)
        if action == "prove":
            cid = str(args.get("criterion_id") or "").strip()
            reason = str(args.get("reason") or "").strip()
            if not cid or not reason:
                return json.dumps({"ok": False, "error": "action='prove' requires non-empty criterion_id and reason"})
            res = goal_store.prove_criterion(
                workspace=workspace,
                criterion_id=cid,
                reason=reason,
                evidence_id=(str(args["evidence_id"]).strip() if args.get("evidence_id") else None),
            )
            return json.dumps(res, indent=2, ensure_ascii=False)
        if action == "propose_revision":
            reason = str(args.get("reason") or "").strip()
            if not reason:
                return json.dumps({"ok": False, "error": "action='propose_revision' requires non-empty reason"})
            res = goal_store.propose_revision(
                rationale=reason,
                proposed_objective=args.get("proposed_objective"),
                proposed_scope=args.get("proposed_scope"),
            )
            return json.dumps(res, indent=2, ensure_ascii=False)
        if action == "block":
            reason = str(args.get("reason") or "").strip() or "blocked (unspecified)"
            return json.dumps(goal_store.set_blocked(reason), indent=2, ensure_ascii=False)
        if action == "clarify":
            reason = str(args.get("reason") or "").strip() or "clarification requested"
            qs = args.get("questions") if isinstance(args.get("questions"), list) else []
            return json.dumps(goal_store.request_clarification(reason, [str(q) for q in qs]), indent=2, ensure_ascii=False)
        return json.dumps({"ok": False, "error": f"unsupported goal action: {action!r}"})

    return _handle
