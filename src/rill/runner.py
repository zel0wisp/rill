"""Core Rill runner: wires FreeHand-derived stdlib Agent with toggleable feature modules.

Supports both:
  - sandbox='local'  : Native Windows (Git Bash / PowerShell) or Linux/macOS execution
  - sandbox='docker' : Isolated Linux Docker container execution (e.g., python:3.12-slim or n132/arvo:*)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from rill.config.models import ModelRegistry
from rill.core.budget import BudgetLedger
from rill.core.goal import GoalStore, build_goal_tool_handler, goal_tool_meta, goal_tool_spec
from rill.core.graph_memory import (
    ExplorationGraphStore,
    blackboard_tool_meta,
    blackboard_tool_spec,
    build_blackboard_tool_handler,
)
from rill.core.outcome import AcceptanceCheck, RunOutcome, evaluate_deliverables
from rill.core.team import TeamManager, TeammateHandle, build_team_tool_handler, team_tool_meta, team_tool_spec
from rill.packs.security import ReadOnlySecurityToolsModule, SubAgentCoordinatorModule, SurfaceMapModule
from rill.packs.security.subagent import PersistentProjectLedger, _extract_subagent_json
from rill.policies import (
    CognitiveStateModule,
    CoverageLedgerModule,
    IndependentRetester,
    IndependentVerifierModule,
    RateLimitGuard,
    StuckGuardModule,
    TierRouterModule,
    build_verify_claim_tool_handler,
    verify_claim_tool_meta,
    verify_claim_tool_spec,
)
from rill.packs.security.hooks import register_security_bash_hooks
from rill.runtime.agent import Agent
from rill.runtime.egress_proxy import DockerEgressProxy
from rill.runtime.win_shell import run_with_tree_timeout

PROMPT_PATH = Path(__file__).resolve().parent / "runtime" / "prompt.md"

PROVIDER_PRESETS: dict[str, dict[str, str]] = {
    "deepseek": {
        "api_base": "https://api.deepseek.com/v1",
        "provider": "openai-chat",
        "api_key_env": "DEEPSEEK_API_KEY",
        "default_model": "deepseek-v4-flash",
    },
    "bigmodel": {
        "api_base": "https://open.bigmodel.cn/api/paas/v4",
        "provider": "openai-chat",
        "api_key_env": "ZHIPU_API_KEY",
        "default_model": "glm-5.3-flash",
    },
    "glm": {
        "api_base": "https://open.bigmodel.cn/api/paas/v4",
        "provider": "openai-chat",
        "api_key_env": "ZHIPU_API_KEY",
        "default_model": "glm-5.3-flash",
    },
    "openai": {
        "api_base": "https://api.openai.com/v1",
        "provider": "openai-responses",
        "api_key_env": "OPENAI_API_KEY",
        "default_model": "gpt-6-sol",
    },
    "anthropic": {
        "api_base": "https://api.anthropic.com",
        "provider": "anthropic",
        "api_key_env": "ANTHROPIC_API_KEY",
        "default_model": "claude-sonnet-5-5",
    },
}


@dataclass
class FeatureConfig:
    cognitive_state: bool = False
    coverage_ledger: bool = False
    stuck_guard: bool = False
    verifier: bool = False
    tier_router: bool = False
    surface_map: bool = False
    enable_subagent: bool = False
    context_pruner: bool = False
    min_coverage_ratio: float = 0.85
    recon_turns: int = 1
    recon_effort: str = "low"
    deep_effort: str = "medium"
    max_subagents: int = 8
    max_total_cost_usd: float | None = 0.40
    max_subagent_depth: int = 1
    max_subagent_concurrency: int = 3
    stuck_hard_stop_nudges: int = 0
    stuck_emit_strategy_nudge: bool = True

    def tag(self) -> str:
        flags = []
        if self.cognitive_state:
            flags.append("cog")
        if self.coverage_ledger:
            flags.append("cov")
        if self.stuck_guard:
            flags.append("stuck")
        if self.verifier:
            flags.append("ver")
        if self.tier_router:
            flags.append("tier")
        if self.surface_map:
            flags.append("map")
        if self.enable_subagent:
            flags.append("sub")
        if self.context_pruner:
            flags.append("prune")
        return "+".join(flags) if flags else "vanilla"


@dataclass
class RunSpec:
    task: str
    workdir: Path
    session_dir: Path | None = None
    focus_subdir: str | None = None
    mode: str = "ctf"  # "ctf" | "audit"
    provider_preset: str | None = None
    model: str | None = None
    api_base: str | None = None
    api_key_env: str | None = None
    provider_wire: str | None = None
    reasoning_effort: str = "medium"
    max_turns: int | None = 30
    max_wall_s: int | None = None
    max_cost_usd: float | None = None
    bash_timeout_s: int = 45
    subagent_timeout_s: int = 300
    tool_output_max_chars: int = 24000
    sandbox: str = "local"  # "local" | "docker"
    docker_image: str = "python:3.12-slim"
    docker_timeout_s: int | None = None
    docker_network: str | None = None
    docker_container_name: str | None = None
    docker_egress_allowlist: list[str] | None = None  # Non-None enables air-gapped --internal net + allowlist proxy
    shared_ledger_path: Path | None = None
    shared_budget_path: Path | None = None
    pricing_per_token: dict[str, float] | None = None
    extra_mounts: list[str] = field(default_factory=list)
    extra_env: dict[str, str] = field(default_factory=dict)
    shell: str | None = None
    features: FeatureConfig = field(default_factory=FeatureConfig)
    verifier_model: str | None = None
    verifier_api_base: str | None = None
    verifier_api_key_env: str | None = None
    acceptance_checks: list[AcceptanceCheck] | None = None
    settlement_enabled: bool = False
    settlement_max_turns: int = 4
    settlement_scope: str = "task_deadline"
    goal_path: Path | None = None
    memory_path: Path | None = None
    blackboard_path: Path | None = None
    cached_surface_map_path: Path | None = None
    enable_goal_tool: bool = False
    enable_team_tool: bool = False
    enable_blackboard_tool: bool | None = None
    profile: str | None = None
    task_id: str | None = None
    event_bus: Any = None
    cancel_event: Any = None
    on_runtime_ready: Any = None
    config_home: Path | None = None
    followup_message: str | None = None
    enable_extensions: bool = True
    extensions_prompt: str | None = None


def load_dotenv(start_dir: Path | None = None) -> None:
    """Load key=value pairs from .env if present (never overwrites existing env vars)."""
    candidates = [Path.cwd() / ".env"]
    if start_dir:
        candidates.insert(0, Path(start_dir) / ".env")
    for env_path in candidates:
        if not env_path.is_file():
            continue
        for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and v and k not in os.environ:
                os.environ[k] = v


@dataclass(frozen=True)
class ResolvedProvider:
    alias: str
    model: str
    api_base: str
    api_key_env: str
    wire: str
    pricing: dict[str, float] | None
    pricing_status: str
    stored_key: str | None
    max_concurrency: int
    slot_key: str


def _resolve_provider_bundle(spec: RunSpec) -> ResolvedProvider:
    """Validate the resolved rate before local startup or Docker dispatch."""
    rp = _select_provider(spec)
    cap = spec.max_cost_usd
    if cap is None and spec.features.enable_subagent:
        cap = spec.features.max_total_cost_usd
    if cap == 0:
        if rp.pricing_status != "free":
            raise ValueError(f"Zero budget requires an explicitly free model. {rp.alias!r} is {rp.pricing_status}.")
        if spec.features.verifier:
            raise ValueError("Zero budget cannot authorize a separately priced verifier. Use a profile without verification.")
    return rp


def _select_provider(spec: RunSpec) -> ResolvedProvider:
    """An explicit provider owns the endpoint, even when other providers offer the same ID."""
    registry = ModelRegistry(home=spec.config_home, workspace=spec.workdir)
    if spec.provider_preset:
        prof = registry.get(spec.provider_preset, alias_only=True)
    elif spec.api_base:
        prof = None
    else:
        prof = registry.get(spec.model or registry.get_default_alias(), require_unique=True)

    if prof is not None:
        model = prof.model if not spec.provider_preset or not spec.model or spec.model == prof.alias else spec.model
        api_base = (spec.api_base or prof.api_base).rstrip("/")
        wire = spec.provider_wire or prof.protocol
        api_key_env = spec.api_key_env or prof.api_key_env
        stored_key = registry.resolve_api_key(prof)
        if not api_key_env and stored_key:
            api_key_env = "RILL_CUSTOM_API_KEY"
        if spec.pricing_per_token is not None:
            pricing, pricing_status = _explicit_pricing(spec.pricing_per_token)
        elif model != prof.model or api_base != prof.api_base.rstrip("/"):
            # An endpoint can serve multiple models with different prices.
            pricing, pricing_status = None, "unknown"
        else:
            pricing = prof.pricing_per_token()
            pricing_status = prof.pricing_status
        return ResolvedProvider(
            alias=prof.alias,
            model=model,
            api_base=api_base,
            api_key_env=api_key_env,
            wire=wire,
            pricing=pricing,
            pricing_status=pricing_status,
            stored_key=stored_key,
            max_concurrency=max(1, int(prof.max_concurrency)),
            slot_key=prof.alias,
        )

    # Allow explicit ad-hoc api_base only when caller explicitly provides endpoint parameters
    if spec.api_base:
        model = spec.model or spec.provider_preset
        if not model:
            raise ValueError("Explicit api_base requires --model to be specified")
        pricing, pricing_status = _explicit_pricing(spec.pricing_per_token)
        return ResolvedProvider(
            alias=spec.provider_preset or "custom",
            model=model,
            api_base=spec.api_base.rstrip("/"),
            api_key_env=spec.api_key_env or "",
            wire=spec.provider_wire or "openai-chat",
            pricing=pricing,
            pricing_status=pricing_status,
            stored_key=None,
            max_concurrency=3,
            slot_key=(spec.provider_preset or "custom"),
        )

    requested = spec.provider_preset or spec.model or "(empty)"
    available = sorted(registry.list_models().keys())
    raise ValueError(
        f"Unknown model or provider {requested!r}. Registered aliases: {available}. "
        "Add a custom endpoint via `rill models add` or pass explicit --api-base."
    )


def _explicit_pricing(rates: dict[str, float] | None) -> tuple[dict[str, float] | None, str]:
    if not rates:
        return None, "unknown"
    if not {"input", "output"}.issubset(rates):
        return None, "partial"
    return rates, "free" if all(float(v) == 0.0 for v in rates.values()) else "complete"


def _resolve_provider(spec: RunSpec) -> tuple[str, str, str, str]:
    rp = _resolve_provider_bundle(spec)
    return rp.model, rp.api_base, rp.api_key_env, rp.wire


def _compose_prompt(spec: RunSpec, modules: dict[str, Any]) -> str:
    base = PROMPT_PATH.read_text(encoding="utf-8").strip()
    if os.name == "nt" and spec.sandbox == "local":
        base += (
            "\n\nEnvironment note: You are running on Windows with bash (Git Bash) and `python` available. "
            'Use forward slashes or quoted paths in bash commands. For temporary files shared between bash and python, use "$TMPDIR/..." instead of /tmp/....'
        )
    if "cognitive" in modules:
        base += modules["cognitive"].prompt_addon()
    if "coverage" in modules:
        base += modules["coverage"].prompt_addon()
    if "surface_map" in modules:
        base += modules["surface_map"].prompt_addon()
    if "subagent" in modules:
        base += modules["subagent"].prompt_addon()
    elif "security_ro_tools" in modules:
        base += modules["security_ro_tools"].prompt_addon()
    if spec.memory_path is not None:
        base += (
            "\n\nRevisable project memory is available at `$RILL_MEMORY_FILE`. "
            "Inspect or update it via `python -m rill.memory query [--scope SCOPE] [--q TEXT]`, "
            "`python -m rill.memory record --kind lesson --scope SCOPE --summary ... --assumption ...`, "
            "or `python -m rill.memory supersede --old-id ID --summary ... --counter-example ...`. "
            "Treat stored lessons as candidate premises and verify them against current inputs."
        )
    if spec.enable_extensions:
        if spec.extensions_prompt is not None:
            if spec.extensions_prompt:
                base += spec.extensions_prompt
        else:
            from rill.extensions.plugins import PluginRegistry
            from rill.extensions.skills import SkillRegistry

            skill_reg = SkillRegistry(home=spec.config_home, workspace=spec.workdir)
            plug_reg = PluginRegistry(home=spec.config_home, workspace=spec.workdir)
            base += skill_reg.render_catalog_prompt()
            base += plug_reg.render_rules_prompt()
    return base + "\n"


def _compose_extensions_prompt(
    spec: RunSpec,
    sess_dir: Path,
    *,
    docker_side: bool,
    catalog: list[dict[str, str]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Prepare Skills/Plugins prompt, staged resources, and an observability report.

    Local runs keep relative references beside the original SKILL.md.  Docker
    runs copy the complete skill tree (SKILL.md + references/scripts/templates)
    into the mounted session so relative links keep the same semantics.
    """
    from rill.extensions.skills import SkillRegistry

    skill_reg = SkillRegistry(home=spec.config_home, workspace=spec.workdir)
    plugins = skill_reg.plugins.list_plugins(include_untrusted=False)
    ext_dir = sess_dir / "rill_meta" / "extensions"
    catalog_host_path = ext_dir / "SKILLS.md"
    skill_stats: dict[str, Any] = {}
    staged = skill_reg.stage_active_skills(ext_dir / "skills" if docker_side else None, plugins=plugins)
    prefix = "/session/rill_meta/extensions" if docker_side else None
    catalog_path = f"{prefix}/SKILLS.md" if prefix else str(catalog_host_path.resolve())
    if catalog is not None:
        catalog.extend(skill_reg.catalog_entries(staged=staged, path_prefix=prefix))
    skill_reg.write_catalog(catalog_host_path, staged=staged, path_prefix=prefix)
    catalog_prompt = skill_reg.render_catalog_prompt(
        staged=staged, path_prefix=prefix, full_catalog_path=catalog_path, stats=skill_stats,
    )
    rules_prompt, rules_report = skill_reg.plugins.prepare_rules(plugins)
    report = {
        "skills": skill_stats,
        "rules": rules_report,
        "staged_resources": docker_side,
        "catalog_file": str(catalog_host_path),
        "prompt_chars": len(catalog_prompt) + len(rules_prompt),
    }
    (ext_dir / "prompt_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return catalog_prompt + rules_prompt, report


def _attach_modules(agent: Agent, spec: RunSpec) -> dict[str, Any]:
    ab = spec.features
    modules: dict[str, Any] = {}
    workdir = Path(spec.workdir).resolve()
    # Keep module metadata inside session_dir (outside workdir) so `ls` stays 100% clean
    meta_dir = agent.h / "rill_meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    agent.extra_env["RILL_META_DIR"] = str(meta_dir)
    if spec.extra_env:
        agent.extra_env.update(spec.extra_env)

    if ab.cognitive_state:
        modules["cognitive"] = CognitiveStateModule(workdir, storage_dir=meta_dir)
    if ab.coverage_ledger:
        modules["coverage"] = CoverageLedgerModule(
            workdir,
            min_coverage_ratio=ab.min_coverage_ratio,
            storage_dir=meta_dir,
            confirmed_count_fn=lambda: int(getattr(modules.get("retester"), "confirmed_count", 0)),
        )
    if ab.stuck_guard:
        modules["stuck"] = StuckGuardModule(
            hard_stop_nudges=ab.stuck_hard_stop_nudges,
            emit_strategy_nudge=ab.stuck_emit_strategy_nudge,
        )
    if ab.verifier:
        modules["verifier"] = IndependentVerifierModule(
            workdir,
            model=spec.verifier_model,
            api_base=spec.verifier_api_base,
            api_key_env=spec.verifier_api_key_env,
            budget_ledger=agent.budget_ledger,
        )
        retester = IndependentRetester(
            workdir,
            model=spec.verifier_model,
            api_base=spec.verifier_api_base,
            api_key_env=spec.verifier_api_key_env,
            budget_ledger=agent.budget_ledger,
        )
        modules["retester"] = retester
        agent.register_tool(
            verify_claim_tool_spec(),
            build_verify_claim_tool_handler(
                retester,
                cfg_getter=lambda: agent.cfg,
                task_getter=lambda: spec.task,
                event_bus=spec.event_bus,
            ),
            verify_claim_tool_meta(),
        )
    if ab.tier_router:
        modules["tier"] = TierRouterModule(
            recon_turns=ab.recon_turns,
            recon_effort=ab.recon_effort,
            deep_effort=ab.deep_effort,
            stuck_guard=modules.get("stuck"),
        )
    if ab.surface_map:
        smap_mod = SurfaceMapModule(
            workdir,
            focus_subdir=spec.focus_subdir,
            storage_dir=meta_dir,
            cached_path=spec.cached_surface_map_path,
        )
        modules["surface_map"] = smap_mod
        agent.extra_env.update(smap_mod.env_vars())
    if ab.enable_subagent and not spec.enable_team_tool:
        # Single-entry rule: when native `team` tool is enabled, do NOT expose duplicate CLI subagent spawning
        resolved = _resolve_provider_bundle(spec)
        sub_mod = SubAgentCoordinatorModule(
            agent.h,
            provider_preset=resolved.alias,
            model=resolved.model,
            max_subagents=ab.max_subagents,
            max_total_cost_usd=ab.max_total_cost_usd,
            max_depth=ab.max_subagent_depth,
            max_concurrency=ab.max_subagent_concurrency,
            budget_path=spec.shared_budget_path,
            ledger_path=spec.shared_ledger_path,
        )
        modules["subagent"] = sub_mod
        agent.extra_env.update(sub_mod.env_vars())
    elif spec.enable_team_tool and (spec.profile == "security" or ab.surface_map):
        # Preserve 0-token read-only static security tools (`map`, `callers`, `ledger`) without duplicating spawning
        ro_mod = ReadOnlySecurityToolsModule(agent.h, ledger_path=spec.shared_ledger_path)
        modules["security_ro_tools"] = ro_mod
        agent.extra_env.update(ro_mod.env_vars())

    # Mount security bash hooks whenever security pack/profile is active, even under native `team` tool!
    if spec.profile == "security" or ab.enable_subagent or ab.surface_map:
        register_security_bash_hooks(agent)

    if spec.memory_path is not None:
        agent.extra_env["RILL_MEMORY_FILE"] = str(spec.memory_path)

    def on_bash_detail(cmd: str, rc: int, dur: float, outfile: Path, text: str) -> str | None:
        notes: list[str] = []
        for key in ("cognitive", "coverage", "stuck"):
            mod = modules.get(key)
            if mod is not None:
                n = mod.on_bash_detail(cmd, rc, dur, outfile, text)
                if n:
                    notes.append(n)
        return "\n".join(notes) if notes else None

    def on_post_turn(ag: Agent) -> str | None:
        stuck = modules.get("stuck")
        if stuck is not None:
            return stuck.post_turn(ag)
        return None

    def on_before_finish(ag: Agent, reply: str) -> str | None:
        cov = modules.get("coverage")
        if cov is not None:
            rej = cov.before_finish(ag, reply)
            if rej:
                return rej
        ver = modules.get("verifier")
        ret = modules.get("retester")
        if ver is not None:
            if ret is not None and getattr(ret, "calls_run", 0) > 0:
                ag.journal(
                    "verifier_check",
                    status="skipped",
                    approved=None,
                    reason=f"covered by independent retester ({ret.calls_run} calls, {ret.claims_checked} claims)",
                )
                return None
            rej = ver.before_finish(ag, reply)
            if rej:
                return rej
        return None

    if any(k in modules for k in ("cognitive", "coverage", "stuck")):
        agent.post_bash_detail_hook = on_bash_detail
    if "stuck" in modules:
        agent.post_turn_hook = on_post_turn
    if "coverage" in modules or "verifier" in modules:
        agent.before_finish_hook = on_before_finish
    if "tier" in modules:
        agent.model_selector_hook = modules["tier"].select_model

    return modules


def _run_local(spec: RunSpec, *, staged_skills: list[dict[str, str]] | None = None) -> dict[str, Any]:
    load_dotenv(spec.workdir)
    workdir = Path(spec.workdir).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    sess_dir = Path(spec.session_dir).resolve() if spec.session_dir else (workdir / ".rill" / f"sess-{uuid.uuid4().hex[:8]}")
    sess_dir.mkdir(parents=True, exist_ok=True)

    rp = _resolve_provider_bundle(spec)
    model, api_base, api_key_env, wire = rp.model, rp.api_base, rp.api_key_env, rp.wire
    pricing, pricing_status, stored_key = rp.pricing, rp.pricing_status, rp.stored_key
    effective_concurrency = min(max(1, int(spec.features.max_subagent_concurrency)), rp.max_concurrency)
    spec.features.max_subagent_concurrency = effective_concurrency
    if api_key_env and stored_key and not os.environ.get(api_key_env):
        os.environ[api_key_env] = stored_key
    use_rate_guard = rp.max_concurrency <= 1 or ("bigmodel.cn" in api_base) or ("z.ai" in api_base)

    cfg = {
        "model": model,
        "api_base": api_base,
        "provider": wire,
        "api_key_env": api_key_env,
        "auth": "api_key",
        "pricing_status": pricing_status,
        **({"pricing_per_token": pricing} if pricing is not None else {}),
        "stream": True,
        "reasoning_effort": spec.reasoning_effort,
        "workdir": str(workdir),
        "shell": spec.shell,
        "max_turns": spec.max_turns,
        "max_wall_s": spec.max_wall_s,
        "max_cost_usd": spec.max_cost_usd,
        "settlement_enabled": spec.settlement_enabled,
        "settlement_max_turns": spec.settlement_max_turns,
        "settlement_scope": spec.settlement_scope,
        "bash_timeout_s": spec.bash_timeout_s,
        "subagent_timeout_s": spec.subagent_timeout_s,
        "tool_output_max_chars": spec.tool_output_max_chars,
        "hide_session_paths": True,
        "prune_stale_tool_outputs": bool(spec.features.context_pruner),
        "status_line": True,
        "progress_updates": False,
        "keep_reasoning_items": True,
        "unbounded_connection_retries": False,
        "retry_budget_s": 45,
        "stream_idle_timeout_ms": 90000,
        "max_concurrency": rp.max_concurrency,
    }
    (sess_dir / "config.json").write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    if spec.followup_message is None or not (sess_dir / "task.md").exists():
        (sess_dir / "task.md").write_text(spec.task, encoding="utf-8")

    agent = Agent(root=sess_dir)
    agent.extra_env["RILL_ENABLE_EXTENSIONS"] = "1" if spec.enable_extensions else "0"
    agent.event_bus = spec.event_bus
    if spec.cancel_event is not None and spec.cancel_event.is_set():
        agent.cancel()
    unified_cap = spec.max_cost_usd if spec.max_cost_usd is not None else (
        spec.features.max_total_cost_usd if spec.features.enable_subagent else None
    )
    task_budget_ledger = BudgetLedger(
        sess_dir / "rill_meta" / "budget_ledger.json",
        max_total_cost_usd=unified_cap,
        hard_limit=True,
    )
    budget_ledger: Any = task_budget_ledger
    global_ledger = _global_budget_ledger(spec)
    if global_ledger is not None:
        from rill.core.budget import CompositeBudgetLedger

        budget_ledger = CompositeBudgetLedger(
            task_budget_ledger, global_ledger, task_id=spec.task_id or str(sess_dir),
        )
    agent.budget_ledger = budget_ledger
    goal_store: GoalStore | None = None
    if spec.enable_goal_tool or spec.goal_path is not None:
        gpath = Path(spec.goal_path) if spec.goal_path else (sess_dir / "rill_meta" / "goal.json")
        goal_store = GoalStore(gpath, objective=spec.task)
        if spec.event_bus is not None:
            spec.event_bus.emit("goal.initialized", actor="system", payload=goal_store.summary())
        if spec.enable_goal_tool:
            agent.register_tool(goal_tool_spec(), build_goal_tool_handler(goal_store, workdir), goal_tool_meta())

    blackboard_store: ExplorationGraphStore | None = None
    bb_enabled = (
        spec.enable_blackboard_tool
        if spec.enable_blackboard_tool is not None
        else bool(
            spec.blackboard_path is not None
            or spec.enable_team_tool
            or spec.memory_path is not None
            or spec.profile == "security"
        )
    )
    if bb_enabled or spec.blackboard_path is not None:
        bb_path = (
            Path(spec.blackboard_path)
            if spec.blackboard_path is not None
            else (Path(spec.memory_path) if spec.memory_path is not None else (sess_dir / "rill_meta" / "blackboard.json"))
        )
        blackboard_store = ExplorationGraphStore(bb_path)
        agent.extra_env["RILL_BLACKBOARD_FILE"] = str(bb_path)
        if bb_enabled:
            agent.register_tool(
                blackboard_tool_spec(),
                build_blackboard_tool_handler(blackboard_store, workdir, actor="parent", event_bus=spec.event_bus),
                blackboard_tool_meta(),
            )

    extension_stats: dict[str, Any] = {}
    skill_index = None
    if spec.enable_extensions:
        from rill.extensions.skill_tool import SkillIndex, skill_tool_meta, skill_tool_spec

        catalog = []
        if staged_skills is not None:
            # Container runs use only the host-selected entries, never a rescan of /work.
            catalog = staged_skills
        elif spec.extensions_prompt is None:
            prompt, extension_stats = _compose_extensions_prompt(
                spec, sess_dir, docker_side=False, catalog=catalog
            )
            spec = replace(spec, extensions_prompt=prompt)
        else:
            from rill.extensions.skills import SkillRegistry

            catalog = SkillRegistry(home=spec.config_home, workspace=workdir).catalog_entries()
        if catalog:
            skill_index = SkillIndex(catalog)
            agent.register_tool(skill_tool_spec(), skill_index.handle, skill_tool_meta())

    modules: dict[str, Any] = {}
    team_manager: TeamManager | None = None
    if spec.enable_team_tool:
        def _team_worker_runner(handle: TeammateHandle, wspec: dict[str, Any]) -> dict[str, Any]:
            child_dir = Path(wspec["session_dir"])
            child_dir.mkdir(parents=True, exist_ok=True)
            child_cfg = {
                "model": model,
                "api_base": api_base,
                "provider": wire,
                "api_key_env": api_key_env,
                "auth": "api_key",
                "pricing_status": pricing_status,
                **({"pricing_per_token": pricing} if pricing is not None else {}),
                "stream": True,
                "reasoning_effort": wspec.get("effort", spec.reasoning_effort),
                "workdir": str(workdir),
                "shell": spec.shell,
                "max_turns": int(wspec.get("max_turns") or 14),
                "max_wall_s": int(wspec.get("max_wall_s") or 300),
                "max_cost_usd": wspec.get("budget_cap_usd"),
                "settlement_enabled": True,
                "settlement_max_turns": 2,
                "settlement_scope": "per_run_budget",
                "bash_timeout_s": spec.bash_timeout_s,
                "tool_output_max_chars": spec.tool_output_max_chars,
                "hide_session_paths": True,
                "prune_stale_tool_outputs": bool(spec.features.context_pruner),
                "status_line": False,
                "progress_updates": False,
                "keep_reasoning_items": True,
                "unbounded_connection_retries": False,
                "retry_budget_s": 45,
                "stream_idle_timeout_ms": 90000,
                "max_concurrency": rp.max_concurrency,
            }
            (child_dir / "config.json").write_text(json.dumps(child_cfg, indent=2, ensure_ascii=False), encoding="utf-8")
            (child_dir / "task.md").write_text(str(wspec["task"]), encoding="utf-8")
            child = Agent(root=child_dir)
            if skill_index is not None:
                child.register_tool(skill_tool_spec(), skill_index.handle, skill_tool_meta())
            if blackboard_store is not None and bb_enabled:
                child.extra_env["RILL_BLACKBOARD_FILE"] = str(blackboard_store.path)
                child.register_tool(
                    blackboard_tool_spec(),
                    build_blackboard_tool_handler(blackboard_store, workdir, actor=handle.name, event_bus=spec.event_bus),
                    blackboard_tool_meta(),
                )
            child.log_to_stderr = False
            child.budget_ledger = budget_ledger
            child.budget_category = "team"
            child.budget_actor = handle.name
            # Parity with campaign sub-agents: attach aligned L2 policies & security hooks (no recursive spawn)
            child_ab = FeatureConfig(
                cognitive_state=spec.features.cognitive_state,
                coverage_ledger=False,
                stuck_guard=spec.features.stuck_guard,
                stuck_emit_strategy_nudge=spec.features.stuck_emit_strategy_nudge,
                stuck_hard_stop_nudges=spec.features.stuck_hard_stop_nudges,
                verifier=False,
                tier_router=spec.features.tier_router,
                surface_map=False,
                enable_subagent=False,
                context_pruner=spec.features.context_pruner,
            )
            child_spec = RunSpec(
                task=str(wspec["task"]),
                workdir=workdir,
                session_dir=child_dir,
                mode=spec.mode,
                provider_preset=rp.alias,
                config_home=spec.config_home,
                model=model,
                api_base=api_base,
                api_key_env=api_key_env,
                provider_wire=wire,
                reasoning_effort=wspec.get("effort", spec.reasoning_effort),
                sandbox="local",
                memory_path=spec.memory_path,
                profile=spec.profile,
                features=child_ab,
                enable_extensions=spec.enable_extensions,
                extensions_prompt=spec.extensions_prompt,
            )
            child_mods = _attach_modules(child, child_spec)
            base_p = _compose_prompt(child_spec, child_mods)
            role_hdr = (
                f"\n[Team Member: {handle.name} | Role: {handle.role}]\n"
                "Focus strictly on your assigned task and return concise, evidence-backed results. "
                "Record important findings, hypotheses, or refuted dead-ends via the `blackboard` tool when available.\n"
            )
            bb_digest_txt = str(wspec.get("blackboard_digest") or "").strip()
            if bb_digest_txt:
                role_hdr += f"\n{bb_digest_txt}\n"
            (child_dir / "prompt.md").write_text(base_p + role_hdr, encoding="utf-8")
            handle._live_steer_cb = lambda msg: child.queue_message(msg)
            handle._live_cancel_cb = child.cancel
            if handle._cancel_event.is_set():
                child.cancel()
            child.run()
            cmeta_p = child_dir / ".state" / "meta.json"
            creply_p = child_dir / "log" / "result.md"
            cmeta = json.loads(cmeta_p.read_text(encoding="utf-8")) if cmeta_p.exists() else {}
            creply = creply_p.read_text(encoding="utf-8", errors="replace") if creply_p.exists() else ""
            return {
                "status": cmeta.get("status") or "done",
                "reply": creply,
                "turns": int(cmeta.get("turn") or 0),
                "cost_usd": cmeta.get("cost_usd"),
                "cost_known": bool(cmeta.get("cost_known", True)),
                "input_tokens": int(cmeta.get("input_tokens") or 0),
                "cached_tokens": int(cmeta.get("cached_tokens") or 0),
                "output_tokens": int(cmeta.get("output_tokens") or 0),
                "model": model,
                "settled_in_ledger": True,
            }

        def _on_team_member_done(handle: TeammateHandle) -> None:
            parsed = _extract_subagent_json(handle.reply or "")
            verified_items = parsed.get("verified") if isinstance(parsed.get("verified"), list) else []
            hyp_items = parsed.get("hypotheses") if isinstance(parsed.get("hypotheses"), list) else []
            ref_items = parsed.get("refuted") if isinstance(parsed.get("refuted"), list) else []

            if blackboard_store is not None:
                preview = " ".join((handle.reply or handle.error or "").split())[:220]
                blackboard_store.add_node(
                    kind="fact",
                    state="settled",
                    scope=f"team:{handle.role[:40]}",
                    source=handle.name,
                    summary=f"Teammate {handle.name} ({handle.role}) finished [{handle.status}, {handle.turns}t]: {preview}",
                    metadata={"teammate": handle.name, "role": handle.role, "status": handle.status, "turns": handle.turns},
                )
                for item in verified_items[:8]:
                    if isinstance(item, dict):
                        s = str(item.get("summary") or item.get("title") or item.get("detail") or item)[:240]
                        ev_ids: list[str] = []
                        fp = item.get("file") or item.get("file_path")
                        if isinstance(fp, str) and fp.strip():
                            ev = blackboard_store.record_evidence(
                                kind="file_excerpt",
                                summary=s,
                                rel_path=fp.strip(),
                                line_range=str(item.get("line") or item.get("line_range") or "") or None,
                                workspace=workdir,
                                actor=handle.name,
                            )
                            ev_ids.append(ev["evidence_id"])
                        blackboard_store.add_node(
                            kind="finding", state="active", scope=f"team:{handle.name}",
                            source=handle.name, summary=s, evidence_ids=ev_ids,
                        )
                for item in hyp_items[:8]:
                    if isinstance(item, dict):
                        s = str(item.get("summary") or item.get("title") or item)[:220]
                        blackboard_store.add_node(
                            kind="hypothesis", state="open", scope=f"team:{handle.name}",
                            source=handle.name, summary=s,
                        )
                for item in ref_items[:8]:
                    if isinstance(item, dict):
                        s = str(item.get("summary") or item.get("reason") or item)[:220]
                        blackboard_store.add_node(
                            kind="refuted", state="refuted", scope=f"team:{handle.name}",
                            source=handle.name, summary=s,
                        )
                blackboard_store.maintain_and_fold(min_cold_rounds=2, min_block_size=3)

            if spec.shared_ledger_path is not None:
                try:
                    cmeta_p = handle.session_dir / ".state" / "meta.json"
                    cmeta = json.loads(cmeta_p.read_text(encoding="utf-8")) if cmeta_p.exists() else {}
                    PersistentProjectLedger(spec.shared_ledger_path).record_subagent_outcome(
                        sub_id=f"team:{handle.name}",
                        role=handle.role,
                        scope=handle.task[:140],
                        status=handle.status,
                        turns=handle.turns,
                        input_tokens=int(cmeta.get("input_tokens") or 0),
                        cached_tokens=int(cmeta.get("cached_tokens") or 0),
                        cost_usd=float(handle.cost_usd or 0.0),
                        hypotheses=[x for x in hyp_items if isinstance(x, dict)],
                        verified=[x for x in verified_items if isinstance(x, dict)],
                        refuted=[x for x in ref_items if isinstance(x, dict)],
                        shard_id=(str(parsed.get("shard_id")) if parsed.get("shard_id") else None),
                    )
                except Exception:
                    pass

            cov_mod = modules.get("coverage")
            if cov_mod is not None and handle.reply:
                try:
                    cov_mod._reload_if_edited()
                    changed_cov = False
                    rep_low = handle.reply
                    for rel_p, meta_p in cov_mod.files.items():
                        if meta_p.get("status") == "unseen" and (rel_p in rep_low or Path(rel_p).name in rep_low):
                            meta_p["status"] = "skimmed"
                            meta_p["touches"] = int(meta_p.get("touches", 0)) + 1
                            changed_cov = True
                    if changed_cov:
                        cov_mod._save()
                except Exception:
                    pass

            if spec.event_bus is not None:
                try:
                    spec.event_bus.emit(
                        "team.member_finished",
                        actor=handle.name,
                        payload={"name": handle.name, "role": handle.role, "status": handle.status, "turns": handle.turns},
                    )
                except Exception:
                    pass

        team_manager = TeamManager(
            team_dir=sess_dir / "rill_meta" / "team",
            workdir=workdir,
            budget_ledger=budget_ledger,
            worker_runner=_team_worker_runner,
            current_depth=0,
            max_depth=max(1, int(spec.features.max_subagent_depth)),
            max_members=max(1, int(spec.features.max_subagents)),
            max_concurrency=effective_concurrency,
            blackboard_digest_fn=(
                (lambda: blackboard_store.render_blackboard_digest(max_chars=2400))
                if blackboard_store is not None
                else None
            ),
            on_member_done=_on_team_member_done,
        )
        agent.register_tool(team_tool_spec(), build_team_tool_handler(team_manager), team_tool_meta())
    modules.update(_attach_modules(agent, spec))
    if spec.enable_extensions and spec.extensions_prompt:
        agent.extra_env["RILL_EXTENSIONS_PROMPT"] = spec.extensions_prompt
    prompt_text = _compose_prompt(spec, modules)
    (sess_dir / "prompt.md").write_text(prompt_text, encoding="utf-8")
    if spec.on_runtime_ready is not None:
        try:
            spec.on_runtime_ready({"cancel_cb": agent.cancel, "team_manager": team_manager, "agent": agent})
        except Exception:
            pass

    t0 = time.time()
    if use_rate_guard:
        RateLimitGuard.acquire_slot(rp.slot_key, max_concurrency=rp.max_concurrency, min_interval_s=2.0)
    followup_reply: str | None = None
    try:
        if spec.followup_message is not None:
            from rill.runtime.agent import Cancelled

            agent.start()
            try:
                f_status, f_summary = agent.submit(spec.followup_message, clear_cancel=False)
                followup_reply = f_summary
                (sess_dir / "log" / "result.md").write_text(f"# {f_status}\n\n{f_summary}\n", encoding="utf-8")
                rc = 1 if f_status in ("error", "stopped_usage_limit") else 0
            except Cancelled:
                agent.last_stop_reason = "cancelled"
                agent.finish("cancelled", "Cancelled by user or control plane.")
                followup_reply = ""
                rc = 130
        else:
            rc = agent.run()
    finally:
        if team_manager is not None:
            team_manager.shutdown_all()
        if use_rate_guard:
            RateLimitGuard.release_slot(rp.slot_key)
    elapsed = round(time.time() - t0, 2)

    meta_path = sess_dir / ".state" / "meta.json"
    result_path = sess_dir / "log" / "result.md"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    reply = (
        followup_reply
        if followup_reply is not None
        else (result_path.read_text(encoding="utf-8", errors="replace") if result_path.exists() else "")
    )

    mod_stats: dict[str, Any] = {}
    if "coverage" in modules:
        mod_stats["coverage"] = modules["coverage"].stats()
    if "stuck" in modules:
        mod_stats["stuck_nudges"] = modules["stuck"].nudges_sent
    if "verifier" in modules:
        vstat = modules["verifier"].stats()
        mod_stats["verifier_checks"] = vstat["checks_run"]
        mod_stats["verifier_rejections"] = vstat["rejections"]
        mod_stats["verifier"] = vstat
    if "tier" in modules:
        mod_stats["tier_escalations"] = modules["tier"].escalations
    if "surface_map" in modules:
        smap = modules["surface_map"].data
        mod_stats["surface_map"] = {
            "total_auditable_files": smap.get("total_auditable_files"),
            "total_shards": smap.get("total_shards"),
        }
    sub_cost = 0.0
    sub_in = 0
    sub_cac = 0
    if "subagent" in modules:
        bstat = modules["subagent"].budget.stats()
        ldg = modules["subagent"].ledger.load()
        runs = ldg.get("subagent_runs") or []
        sub_cost = sum(float(x.get("cost_usd") or 0.0) for x in runs)
        sub_in = sum(int(x.get("input_tokens") or 0) for x in runs)
        sub_cac = sum(int(x.get("cached_tokens") or 0) for x in runs)
        if sub_cost > 0:
            budget_ledger.settle(
                "subagent",
                actual_usd=round(sub_cost, 6),
                cost_known=True,
                actor="subagent_pool",
                input_tokens=sub_in,
                cached_tokens=sub_cac,
                note=f"{len(runs)} subagent runs",
            )
        mod_stats["subagent"] = {
            **bstat,
            "covered_shards": ldg.get("covered_shards") or [],
            "ledger_hypotheses": len(ldg.get("hypotheses") or []),
            "ledger_verified": len(ldg.get("verified") or []),
            "sub_input_tokens": sub_in,
            "sub_cached_tokens": sub_cac,
            "sub_cost_usd": round(sub_cost, 6),
        }

    bsum = budget_ledger.summary()
    total_known = bool(meta.get("cost_known", True) and bsum.get("cost_known", True))
    effective_checks = spec.acceptance_checks
    if effective_checks is None and goal_store is not None:
        gdata = goal_store.load()
        if gdata.get("criteria"):
            from rill.core.goal import _criterion_definition

            effective_checks = [_criterion_definition(c).to_acceptance_check() for c in gdata["criteria"]]
    acceptance = evaluate_deliverables(workdir, effective_checks)
    # Honest model_claim semantics: NEVER infer "completed" from bare status=="done" text replies
    # (which would misclassify honest failure reports like "cannot complete due to missing data"!).
    if goal_store is not None:
        g_status = str(goal_store.load().get("status") or "active")
        claim_map = {
            "satisfied": "completed",
            "blocked": "blocked",
            "needs_clarification": "needs_clarification",
            "proposed_revision": "proposed_revision",
            "partial": "partial",
        }
        model_claim = claim_map.get(g_status, "unclaimed")
    else:
        model_claim = "unknown"
    outcome = RunOutcome(
        stop_reason=agent.last_stop_reason or str(meta.get("status") or "unknown"),
        model_claim=model_claim,
        acceptance=acceptance,
    )
    return {
        "harness": f"Rill({spec.features.tag()})",
        "sandbox": "local",
        "platform": os.name,
        "mode": spec.mode,
        "model": model,
        "exit_code": rc,
        "status": meta.get("status"),
        "stop_reason": agent.last_stop_reason,
        "elapsed_s": elapsed,
        "turns": meta.get("turn"),
        "tool_calls": meta.get("tool_calls"),
        "input_tokens": int(meta.get("input_tokens") or 0) + sub_in,
        "cached_tokens": int(meta.get("cached_tokens") or 0) + sub_cac,
        "output_tokens": meta.get("output_tokens"),
        "reasoning_tokens": meta.get("reasoning_tokens"),
        "last_context_tokens": meta.get("last_context_tokens"),
        "cost_usd": bsum["settled_usd"] if total_known else None,
        "cost_known": total_known,
        "budget_summary": bsum,
        "outcome": outcome.to_dict(),
        "effective_config": {
            "profile": spec.profile,
            "settlement_enabled": spec.settlement_enabled,
            "settlement_scope": spec.settlement_scope,
            "enable_goal_tool": spec.enable_goal_tool,
            "enable_team_tool": spec.enable_team_tool,
            "memory_enabled": spec.memory_path is not None,
            "features": asdict(spec.features),
        },
        **({"goal_summary": goal_store.summary()} if goal_store is not None else {}),
        **({"team_summary": team_manager.status()} if team_manager is not None else {}),
        **({"blackboard_summary": blackboard_store.summary()} if blackboard_store is not None else {}),
        **({"profile": spec.profile} if spec.profile else {}),
        "session_dir": str(sess_dir),
        "module_stats": mod_stats,
        "extensions_stats": extension_stats,
        "reply": reply,
    }


def _run_docker(spec: RunSpec, *, provider: ResolvedProvider | None = None) -> dict[str, Any]:
    if provider is None:
        load_dotenv(spec.workdir)
    workdir = Path(spec.workdir).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    sess_dir = Path(spec.session_dir).resolve() if spec.session_dir else (workdir / ".rill" / f"sess-{uuid.uuid4().hex[:8]}")
    sess_dir.mkdir(parents=True, exist_ok=True)

    rp = provider or _resolve_provider_bundle(spec)
    model, api_base, api_key_env, wire, pricing, stored_key = (
        rp.model, rp.api_base, rp.api_key_env, rp.wire, rp.pricing, rp.stored_key
    )
    spec.features.max_subagent_concurrency = min(
        max(1, int(spec.features.max_subagent_concurrency)), rp.max_concurrency
    )
    api_key = (os.environ.get(api_key_env, "") if api_key_env else "") or (stored_key or "")
    use_rate_guard = rp.max_concurrency <= 1 or ("bigmodel.cn" in api_base) or ("z.ai" in api_base)

    ext_prompt = ""
    staged_skills: list[dict[str, str]] = []
    extension_stats: dict[str, Any] = {}
    if spec.enable_extensions:
        ext_prompt, extension_stats = _compose_extensions_prompt(
            spec, sess_dir, docker_side=True, catalog=staged_skills
        )

    src_root = Path(__file__).resolve().parent.parent  # .../src
    payload = {
        "task": spec.task,
        "followup_message": spec.followup_message,
        "enable_extensions": spec.enable_extensions,
        "extensions_prompt": ext_prompt,
        "staged_skills": staged_skills,
        "workdir": "/work",
        "session_dir": "/session",
        "focus_subdir": spec.focus_subdir,
        "mode": spec.mode,
        "provider_preset": rp.alias,
        "model": model,
        "api_base": api_base,
        "api_key_env": api_key_env,
        "provider_wire": wire,
        "pricing_per_token": pricing,
        "reasoning_effort": spec.reasoning_effort,
        "max_turns": spec.max_turns,
        "max_wall_s": spec.max_wall_s,
        "max_cost_usd": spec.max_cost_usd,
        "settlement_enabled": spec.settlement_enabled,
        "settlement_max_turns": spec.settlement_max_turns,
        "settlement_scope": spec.settlement_scope,
        "bash_timeout_s": spec.bash_timeout_s,
        "subagent_timeout_s": spec.subagent_timeout_s,
        "tool_output_max_chars": spec.tool_output_max_chars,
        "sandbox": "local",
        "shared_ledger_path": spec.shared_ledger_path.as_posix() if spec.shared_ledger_path else None,
        "shared_budget_path": spec.shared_budget_path.as_posix() if spec.shared_budget_path else None,
        "goal_path": spec.goal_path.as_posix() if spec.goal_path else None,
        "memory_path": spec.memory_path.as_posix() if spec.memory_path else None,
        "blackboard_path": spec.blackboard_path.as_posix() if spec.blackboard_path else None,
        "cached_surface_map_path": spec.cached_surface_map_path.as_posix() if spec.cached_surface_map_path else None,
        "enable_goal_tool": spec.enable_goal_tool,
        "enable_team_tool": spec.enable_team_tool,
        "enable_blackboard_tool": spec.enable_blackboard_tool,
        "settlement_enabled": spec.settlement_enabled,
        "settlement_max_turns": spec.settlement_max_turns,
        "settlement_scope": spec.settlement_scope,
        "profile": spec.profile,
        "extra_env": dict(spec.extra_env),
        "features": asdict(spec.features),
        "verifier_model": spec.verifier_model,
        "verifier_api_base": spec.verifier_api_base,
        "verifier_api_key_env": spec.verifier_api_key_env,
    }
    (sess_dir / "docker_spec.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")

    py_bootstrap = (
        "import json, pathlib; "
        "from rill.runner import RunSpec, FeatureConfig, _run_local; "
        "d = json.loads(pathlib.Path('/session/docker_spec.json').read_text()); "
        "skills = d.pop('staged_skills'); "
        "ab = FeatureConfig(**d.pop('features')); "
        "sl = d.pop('shared_ledger_path', None); sb = d.pop('shared_budget_path', None); gp = d.pop('goal_path', None); mp = d.pop('memory_path', None); bp = d.pop('blackboard_path', None); sm = d.pop('cached_surface_map_path', None); "
        "spec = RunSpec(workdir=pathlib.Path(d.pop('workdir')), session_dir=pathlib.Path(d.pop('session_dir')), "
        "shared_ledger_path=pathlib.Path(sl) if sl else None, shared_budget_path=pathlib.Path(sb) if sb else None, "
        "goal_path=pathlib.Path(gp) if gp else None, memory_path=pathlib.Path(mp) if mp else None, "
        "blackboard_path=pathlib.Path(bp) if bp else None, cached_surface_map_path=pathlib.Path(sm) if sm else None, features=ab, **d); "
        "res = _run_local(spec, staged_skills=skills); "
        "pathlib.Path('/session/docker_result.json').write_text(json.dumps(res, ensure_ascii=False, indent=2))"
    )
    container_name = spec.docker_container_name or f"rill-{uuid.uuid4().hex[:10]}"

    proxy_mgr: DockerEgressProxy | None = None
    eff_network = spec.docker_network
    proxy_env: dict[str, str] = {}
    if spec.docker_egress_allowlist is not None:
        allow_hosts = list(spec.docker_egress_allowlist)
        for url in (api_base, spec.verifier_api_base):
            if url:
                h = urlparse(url).hostname
                if h:
                    allow_hosts.append(h)
        proxy_mgr = DockerEgressProxy(allow_hosts, image=spec.docker_image)

    docker_timeout = (
        int(spec.docker_timeout_s)
        if spec.docker_timeout_s
        else (max(600, int(spec.max_wall_s) + 120) if spec.max_wall_s else 600)
    )
    t0 = time.time()
    if use_rate_guard:
        RateLimitGuard.acquire_slot(rp.slot_key, max_concurrency=rp.max_concurrency, min_interval_s=2.0)
    try:
        if proxy_mgr is not None:
            eff_network, proxy_url = proxy_mgr.start()
            proxy_env = {
                "HTTP_PROXY": proxy_url,
                "HTTPS_PROXY": proxy_url,
                "http_proxy": proxy_url,
                "https_proxy": proxy_url,
                "NO_PROXY": "localhost,127.0.0.1",
                "no_proxy": "localhost,127.0.0.1",
            }
            # Ensure proxy logs stay inspectable in session_dir on stop
        cmd = [
            "docker", "run", "--rm",
            "--name", container_name,
            "-e", "PYTHONPATH=/rill_src",
            "-e", f"{api_key_env}={api_key}",
        ]
        if eff_network:
            cmd.extend(["--network", eff_network])
        for k, v in proxy_env.items():
            cmd.extend(["-e", f"{k}={v}"])
        for k, v in (spec.extra_env or {}).items():
            cmd.extend(["-e", f"{k}={v}"])
        cmd.extend([
            "-v", f"{str(src_root.resolve())}:/rill_src:ro",
            "-v", f"{str(sess_dir.resolve())}:/session",
            "-v", f"{str(workdir.resolve())}:/work",
        ])
        for mnt in (spec.extra_mounts or []):
            cmd.extend(["-v", mnt])
        cmd.extend([
            "-w", "/work",
            spec.docker_image,
            "python3", "-c", py_bootstrap,
        ])
        if spec.on_runtime_ready is not None:
            def _cancel_docker() -> None:
                subprocess.run(
                    ["docker", "rm", "-f", container_name],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
            try:
                spec.on_runtime_ready({"cancel_cb": _cancel_docker, "team_manager": None, "agent": None})
            except Exception:
                pass
        if spec.cancel_event is not None and spec.cancel_event.is_set():
            rc, stdout_text, stderr_text, timed_out = 130, "", "cancelled before container start", False
        else:
            rc, stdout_text, stderr_text, timed_out = run_with_tree_timeout(cmd, timeout_s=docker_timeout)
        if timed_out or (spec.cancel_event is not None and spec.cancel_event.is_set()):
            subprocess.run(
                ["docker", "rm", "-f", container_name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
    finally:
        if proxy_mgr is not None:
            try:
                plogs = subprocess.run(
                    ["docker", "logs", proxy_mgr.container_name],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                    check=False,
                )
                (sess_dir / "egress_proxy.log").write_text(
                    (plogs.stderr or "") + (plogs.stdout or ""),
                    encoding="utf-8",
                )
            except Exception:
                pass
            proxy_mgr.stop()
        if use_rate_guard:
            RateLimitGuard.release_slot(rp.slot_key)
    elapsed = round(time.time() - t0, 2)

    out_json = sess_dir / "docker_result.json"
    if out_json.exists():
        res = json.loads(out_json.read_text(encoding="utf-8"))
        res["sandbox"] = f"docker:{spec.docker_image}"
        res["elapsed_s"] = elapsed
        if extension_stats:
            res["extensions_stats"] = extension_stats
        return res
    was_cancelled = spec.cancel_event is not None and spec.cancel_event.is_set()
    return {
        "harness": f"Rill({spec.features.tag()})",
        "sandbox": f"docker:{spec.docker_image}",
        "model": model,
        "status": "cancelled" if was_cancelled else ("timeout" if timed_out else "error"),
        "stop_reason": "cancelled" if was_cancelled else ("timeout" if timed_out else "error"),
        "exit_code": rc,
        "elapsed_s": elapsed,
        "error": (stderr_text or stdout_text)[-800:],
        "reply": "",
    }


def _global_budget_ledger(spec: RunSpec) -> Any:
    """Return the shared global ledger for this run when a RILL_HOME is configured."""
    if spec.config_home is None:
        return None
    from rill.core.budget import GlobalBudgetLedger

    return GlobalBudgetLedger.from_home(spec.config_home, task_id=spec.task_id or "")


def _global_budget_exhausted_result(
    spec: RunSpec, summary: dict[str, Any], reason: str = "",
) -> dict[str, Any]:
    reason = reason or f"global {summary.get('exhausted_reason') or 'budget'} limit reached"
    return {
        "harness": f"Rill({spec.features.tag()})",
        "sandbox": f"docker:{spec.docker_image}",
        "platform": os.name,
        "mode": spec.mode,
        "model": spec.model or "",
        "exit_code": 1,
        "status": "stopped_max_cost",
        "stop_reason": "budget_exhausted",
        "elapsed_s": 0.0,
        "turns": 0,
        "tool_calls": 0,
        "cost_usd": 0.0,
        "cost_known": True,
        "budget_summary": {"settled_usd": 0.0, "cost_known": True, "global": summary},
        "outcome": {"stop_reason": "budget_exhausted", "model_claim": "unclaimed",
                    "acceptance": {"status": "not_applicable", "checks": []}},
        "reply": f"[budget] {reason}; no new request was sent.",
        "session_dir": str(spec.session_dir or ""),
    }


def run_agent(spec: RunSpec) -> dict[str, Any]:
    if spec.sandbox != "docker":
        return _run_local(spec)
    gl = _global_budget_ledger(spec)
    if gl is None:
        return _run_docker(spec)

    # The container has a private task ledger. Hold its maximum spend on the
    # host until it reports back so parallel waves cannot reuse the same funds.
    summary = gl.summary()
    limits = [summary[p]["remaining_usd"] for p in ("day", "month")
              if summary[p]["remaining_usd"] is not None]
    provider = None
    reservation_id = None
    task_id = spec.task_id or str(spec.session_dir or "")
    if limits:
        load_dotenv(spec.workdir)
        provider = _resolve_provider_bundle(spec)
        free = provider.pricing_status == "free" and not spec.features.verifier
        cap = spec.max_cost_usd
        if cap is None and spec.features.enable_subagent:
            cap = spec.features.max_total_cost_usd
        if cap is not None:
            limits.append(cap)
        if not free:
            amount = min(limits)
            if amount <= 0 or round(amount, 6) <= 0:
                return _global_budget_exhausted_result(spec, summary)
            hold = gl.reserve(
                "parent", estimated_usd=amount, model=provider.model, task_id=task_id,
                cost_known=provider.pricing_status in ("complete", "free"), note="docker wave",
            )
            if not hold.ok:
                return _global_budget_exhausted_result(spec, gl.summary(), hold.reason)
            reservation_id = hold.reservation_id
            spec = replace(spec, max_cost_usd=amount)

    try:
        res = _run_docker(spec, provider=provider)
    except BaseException:
        if reservation_id:
            gl.release(reservation_id)
        raise
    cost = res.get("cost_usd")
    known = bool(res.get("cost_known", True)) and isinstance(cost, (int, float))
    settled = gl.settle(
        str(res.get("budget_category") or "parent"), reservation_id=reservation_id,
        actual_usd=float(cost) if known else None, cost_known=known,
        model=str(res.get("model") or spec.model or ""), task_id=task_id,
        note="docker delayed settlement",
    )
    return {**res, "global_budget": settled}
