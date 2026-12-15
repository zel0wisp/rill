"""Rill Core (L1 Agent OS Kernel) — pure mechanism, zero domain or policy coupling."""
from __future__ import annotations

from rill.core.budget import BudgetLedger, BudgetReservation
from rill.core.events import EVENT_SCHEMA_VERSION, KNOWN_EVENT_TYPES, EventBus, RillEvent, read_events_jsonl
from rill.core.goal import (
    GoalConstraint,
    GoalCriterion,
    GoalStore,
    build_goal_tool_handler,
    goal_tool_meta,
    goal_tool_spec,
)
from rill.core.graph_memory import ExplorationGraphStore
from rill.core.lifecycle import (
    ALLOWED_TRANSITIONS,
    TASK_STATUSES,
    TERMINAL_STATUSES,
    InvalidTransitionError,
    TaskLifecycleStore,
    TaskRecord,
    ack_cancel_request,
    cancel_request_path_for,
    clear_cancel_request,
    new_task_id,
    read_cancel_request,
    write_cancel_request,
)
from rill.core.outcome import AcceptanceCheck, AcceptanceResult, RunOutcome, evaluate_deliverables
from rill.core.settlement import SettlementConfig, SettlementTracker, build_settlement_prompt
from rill.core.team import (
    TeamManager,
    TeammateHandle,
    build_team_tool_handler,
    team_tool_meta,
    team_tool_spec,
)
from rill.core.tool_meta import ToolMeta, ToolRegistry, default_bash_tool_meta

__all__ = [
    "ALLOWED_TRANSITIONS",
    "AcceptanceCheck",
    "AcceptanceResult",
    "BudgetLedger",
    "BudgetReservation",
    "EVENT_SCHEMA_VERSION",
    "EventBus",
    "ExplorationGraphStore",
    "GoalConstraint",
    "GoalCriterion",
    "GoalStore",
    "InvalidTransitionError",
    "KNOWN_EVENT_TYPES",
    "RillEvent",
    "RunOutcome",
    "SettlementConfig",
    "SettlementTracker",
    "TASK_STATUSES",
    "TERMINAL_STATUSES",
    "TaskLifecycleStore",
    "TaskRecord",
    "TeamManager",
    "TeammateHandle",
    "ToolMeta",
    "ToolRegistry",
    "ack_cancel_request",
    "build_goal_tool_handler",
    "build_settlement_prompt",
    "build_team_tool_handler",
    "cancel_request_path_for",
    "clear_cancel_request",
    "default_bash_tool_meta",
    "evaluate_deliverables",
    "goal_tool_meta",
    "goal_tool_spec",
    "new_task_id",
    "read_cancel_request",
    "read_events_jsonl",
    "team_tool_meta",
    "team_tool_spec",
    "write_cancel_request",
]
