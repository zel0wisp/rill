"""Bounded, dual-semantic Settlement (L1 mechanism, inspired by ARTEX wrapup.go).

When a run hits its budget or deadline, instead of abruptly disabling every tool (which loses
unwritten deliverables) OR letting the agent loop forever during wrap-up:
  1. Disables exploration/spawning tools based on ToolMeta while keeping persistence/prove tools available.
  2. Enforces a hard turn cap (`max_turns`, default 4) AND early-exits immediately if a settlement
     turn performs zero state-writing actions (`stop_on_no_write=True`).
  3. Distinguishes two distinct semantics:
     - `per_run_budget`: this run/wave budget ended, but the broader campaign/task may resume.
     - `task_deadline`: the entire task/campaign deadline is reached; stop exploring and finalize deliverables.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SettlementConfig:
    max_turns: int = 4
    stop_on_no_write: bool = True
    reason: str = "task_deadline"  # "per_run_budget" | "task_deadline" | "stuck_circuit_breaker"


def build_settlement_prompt(reason: str, *, turns_remaining: int, detail: str = "") -> str:
    extra = f" ({detail})" if detail else ""
    if reason == "per_run_budget":
        return (
            f"[harness] settlement (per-run budget reached{extra}; up to {turns_remaining} wrap-up turns): "
            "this run/wave is ending, but the overall task may continue in a subsequent wave. "
            "New exploration and spawning are disabled. Persist any unrecorded findings, files, or state "
            "to disk now, then provide a concise handoff summary. Do NOT emit [CAMPAIGN_COMPLETE] unless "
            "the overall objective is genuinely finished; omitting it lets the next wave continue. "
            "If you have nothing left to write, conclude immediately."
        )
    if reason == "stuck_circuit_breaker":
        return (
            f"[harness] settlement (circuit breaker triggered{extra}; up to {turns_remaining} wrap-up turns): "
            "new exploration and spawning are disabled. Persist any verified state/files already obtained "
            "and summarize blockers and next steps clearly."
        )
    # Default: task_deadline
    return (
        f"[harness] settlement (overall task deadline reached{extra}; up to {turns_remaining} wrap-up turns): "
        "the entire task is ending now. New exploration and spawning are disabled. "
        "Persist all verified deliverables/evidence to disk and finalize completion checks now; "
        "do not start new investigations. If nothing further needs to be written, conclude immediately."
    )


class SettlementTracker:
    """Tracks bounded settlement turns and triggers early-exit when no state write occurs."""

    def __init__(self, cfg: SettlementConfig) -> None:
        self.cfg = cfg
        self.active: bool = False
        self.turns_used: int = 0
        self.total_writes: int = 0
        self.exit_reason: str | None = None

    def start(self) -> None:
        self.active = True
        self.turns_used = 0
        self.total_writes = 0
        self.exit_reason = None

    @property
    def turns_remaining(self) -> int:
        return max(0, self.cfg.max_turns - self.turns_used)

    def should_continue(self) -> bool:
        return self.active and self.turns_used < self.cfg.max_turns and self.exit_reason is None

    def record_turn(self, *, writes_in_turn: int, had_tool_calls: bool) -> str | None:
        """Advance one settlement turn; return an exit reason if settlement should terminate now."""
        self.turns_used += 1
        self.total_writes += max(0, int(writes_in_turn))
        if not had_tool_calls:
            self.exit_reason = "settlement_completed"
            self.active = False
            return self.exit_reason
        if self.cfg.stop_on_no_write and writes_in_turn <= 0:
            self.exit_reason = "settlement_no_new_write"
            self.active = False
            return self.exit_reason
        if self.turns_used >= self.cfg.max_turns:
            self.exit_reason = "settlement_max_turns"
            self.active = False
            return self.exit_reason
        return None
