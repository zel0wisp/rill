"""Unified Profile Resolver (`neutral` | `objective` | `security`) shared across `rill run`, `rill campaign`, `rill eval`, and `heldout_gate`.

Guarantees:
  - `neutral`   : Research baseline — pure L1 Agent OS kernel, ALL L2 policies OFF, L3 unmounted.
  - `objective` : Objective-feedback-only baseline — L1 kernel + objective stagnation fact logging ONLY
                  (`stuck_guard=True`, `stuck_emit_strategy_nudge=False`), zero strategy advice, L3 unmounted.
  - `security`  : Default competition/audit profile — mounts L3 `rill.packs.security` AND enables proven L2 policies.
"""
from __future__ import annotations

from dataclasses import asdict
from typing import Any

from rill.runner import FeatureConfig

VALID_PROFILES = ("neutral", "objective", "security")


def resolve_profile(
    profile: str = "security",
    *,
    mode: str = "audit",
    enable_subagent: bool = False,
    max_subagents: int = 8,
    max_total_cost_usd: float | None = 0.40,
    overrides: dict[str, Any] | None = None,
) -> tuple[FeatureConfig, dict[str, Any]]:
    prof = (profile or "security").strip().lower()
    if prof not in VALID_PROFILES:
        raise ValueError(f"Unsupported profile {profile!r}; expected one of {VALID_PROFILES}")

    if prof == "neutral":
        ab = FeatureConfig(
            cognitive_state=False,
            coverage_ledger=False,
            stuck_guard=False,
            stuck_emit_strategy_nudge=False,
            verifier=False,
            tier_router=False,
            surface_map=False,
            enable_subagent=bool(enable_subagent),
            context_pruner=False,
            max_subagents=max_subagents,
            max_total_cost_usd=max_total_cost_usd,
        )
        packs: list[str] = []
    elif prof == "objective":
        # Objective facts ONLY: records stagnation facts without injecting strategy-shift advice
        ab = FeatureConfig(
            cognitive_state=False,
            coverage_ledger=False,
            stuck_guard=True,
            stuck_emit_strategy_nudge=False,
            verifier=False,
            tier_router=False,
            surface_map=False,
            enable_subagent=bool(enable_subagent),
            context_pruner=False,
            max_subagents=max_subagents,
            max_total_cost_usd=max_total_cost_usd,
        )
        packs = []
    else:
        # `security` profile: competition/audit default — security pack + proven L2 feedback policies
        ab = FeatureConfig(
            cognitive_state=True,
            coverage_ledger=(mode == "audit"),
            stuck_guard=True,
            stuck_emit_strategy_nudge=True,
            verifier=(mode == "audit"),
            tier_router=True,
            surface_map=(mode == "audit"),
            enable_subagent=bool(enable_subagent),
            context_pruner=True,
            max_subagents=max_subagents,
            max_total_cost_usd=max_total_cost_usd,
        )
        packs = ["rill.packs.security"]

    if overrides:
        for k, v in overrides.items():
            if hasattr(ab, k) and v is not None:
                setattr(ab, k, v)

    effective_meta = {
        "profile": prof,
        "mode": mode,
        "packs": packs,
        "capabilities": ["bash", *(["subagent"] if ab.enable_subagent else [])],
        "boundaries": ["sandbox", "budget_ledger", "settlement"],
        "objective_feedback": ["stagnation_fact"] if (ab.stuck_guard and not ab.stuck_emit_strategy_nudge) else [],
        "feedback_policies": [
            name
            for name, on in [
                ("cognitive_state", ab.cognitive_state),
                ("coverage_ledger", ab.coverage_ledger),
                ("stuck_strategy_nudge", ab.stuck_guard and ab.stuck_emit_strategy_nudge),
                ("verifier", ab.verifier),
                ("tier_router", ab.tier_router),
                ("context_pruner", ab.context_pruner),
            ]
            if on
        ],
        "features": asdict(ab),
    }
    return ab, effective_meta
