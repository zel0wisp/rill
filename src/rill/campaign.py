"""Long-horizon multi-wave Campaign engine with a Sapper-v2-style Zero-Strategy Watchdog.

Design philosophy:
- **Model-Driven Autonomy (Dual-Trigger Handoff)**: The harness NEVER dictates audit strategy
  or fixed workflows. The model decides when to wrap up a phase for a fresh context window
  (simply by concluding its reply with a handoff summary) or when the entire mission is
  complete (`[CAMPAIGN_COMPLETE]`). Outer wave limits (`wave_max_wall_s`, `wave_max_turns`)
  serve only as generous safety nets.
- **Zero-Strategy Guardian Watchdog** (inspired by `N1nEmAn/sapper-v2`): An independent
  non-strategic background monitor watches heartbeats (`journal.jsonl`, `harness.log`,
  sub-agent logs, `ledger.json`), global wall-clock buzzer, global USD cost ceiling, and
  cross-wave loop/stall streaks — automatically killing stalled containers and aborting
  runaway campaigns before budget is wasted.
- **Cross-Wave Persistent Ledger**: Every wave gets a fresh context window (and fresh Docker
  container when `sandbox='docker'`) while sharing one persistent `$RILL_LEDGER_FILE` and
  `$RILL_BUDGET_FILE` across the entire campaign.
"""
from __future__ import annotations

import itertools
import json
import os
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from rill.core.goal import GoalConstraint, GoalCriterion, GoalStore, _criterion_definition
from rill.core.graph_memory import ExplorationGraphStore
from rill.core.outcome import AcceptanceCheck, RunOutcome, evaluate_deliverables
from rill.packs.security.subagent import PersistentProjectLedger, SharedBudgetPool
from rill.profiles import resolve_profile
from rill.runner import FeatureConfig, RunSpec, run_agent

CAMPAIGN_COMPLETE_MARKER = "[CAMPAIGN_COMPLETE]"


@dataclass
class CampaignConfig:
    task: str
    workdir: Path
    campaign_dir: Path
    mode: str = "audit"
    provider_preset: str | None = None
    model: str | None = None
    reasoning_effort: str = "medium"
    sandbox: str = "docker"  # "docker" | "local"
    docker_image: str = "rill-sandbox:latest"
    docker_network: str | None = None
    docker_egress_allowlist: list[str] | None = None  # None = normal Docker network; pass [] or hosts with --airgap for offline isolation
    extra_mounts: list[str] = field(default_factory=list)
    extra_env: dict[str, str] = field(default_factory=dict)
    acceptance_checks: list[AcceptanceCheck] | None = None
    resume: bool = False
    enable_goal_tool: bool = False
    enable_team_tool: bool = False
    settlement_enabled: bool = False
    settlement_max_turns: int = 4
    profile: str = "security"
    memory_path: Path | None = None
    task_id: str | None = None
    event_bus: Any = None
    cancel_event: threading.Event | None = None
    on_runtime_ready: Any = None
    goal_constraints: list[GoalConstraint] | None = None
    goal_scope: list[str] | None = None
    goal_criteria: list[GoalCriterion] | None = None
    # Generous outer campaign budgets (governed by model self-handoff + wall-clock + cost + StuckGuard + 60K pruner)
    max_total_wall_s: int | None = 18000       # 5 hours total hard buzzer
    max_total_cost_usd: float | None = 2.50    # Global USD ceiling (parent + all sub-agents)
    wave_max_wall_s: int = 3600         # 60 min generous per-wave safety cap (model decides earlier)
    wave_max_turns: int | None = None   # Unlimited by default so tight turn caps never interrupt healthy runs mid-stride
    max_waves: int | None = 24
    # Watchdog resilience & loop circuit-breaker settings
    stall_timeout_s: int = 600          # Kill & recover if no heartbeat for 10 min
    watchdog_poll_s: float = 15.0
    max_consecutive_bad_waves: int = 2  # Abort campaign after N consecutive stuck/stalled/error 0-progress waves
    max_consecutive_zero_delta_waves: int = 3  # Abort if N consecutive waves yield zero ledger/report progress
    # Sub-agent & module settings
    max_subagents_total: int = 80
    max_subagent_concurrency: int = 3
    stuck_hard_stop_nudges: int = 4     # Inner StuckGuard circuit breaker after N consecutive unrecovered nudges
    enable_verifier: bool = True
    enable_context_pruner: bool = True
    config_home: Path | None = None
    require_acceptance: bool = False
    enable_extensions: bool = True


def _latest_activity_mtime(paths: list[Path]) -> float:
    latest = 0.0
    for base in paths:
        if not base.exists():
            continue
        try:
            if base.is_file():
                latest = max(latest, base.stat().st_mtime)
            elif base.is_dir():
                latest = max(latest, base.stat().st_mtime)
                # Check direct log files + shallow subagent log dirs (never deep workspace walks)
                for p in base.rglob("*"):
                    if p.is_file() and p.suffix in (".jsonl", ".log", ".json", ".txt", ".md"):
                        try:
                            latest = max(latest, p.stat().st_mtime)
                        except OSError:
                            pass
        except OSError:
            pass
    return latest


def _ledger_snapshot(ledger_path: Path) -> dict[str, int]:
    if not ledger_path.is_file():
        return {"shards": 0, "verified": 0, "hypotheses": 0, "refuted": 0, "subagent_runs": 0}
    try:
        d = json.loads(ledger_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"shards": 0, "verified": 0, "hypotheses": 0, "refuted": 0, "subagent_runs": 0}
    return {
        "shards": len(d.get("covered_shards") or []),
        "verified": len(d.get("verified") or []),
        "hypotheses": len(d.get("hypotheses") or []),
        "refuted": len(d.get("refuted") or []),
        "subagent_runs": len(d.get("subagent_runs") or []),
    }


def _ledger_delta(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    return {k: max(0, after.get(k, 0) - before.get(k, 0)) for k in ("shards", "verified", "hypotheses", "refuted", "subagent_runs")}


def _docker_force_kill(container_name: str) -> None:
    try:
        subprocess.run(
            ["docker", "rm", "-f", container_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    except Exception:
        pass


class CampaignWatchdog:
    """Zero-strategy Sapper-v2-style background guardian for a running wave."""

    def __init__(
        self,
        *,
        campaign_dir: Path,
        meta_dir: Path,
        campaign_t0: float,
        max_total_wall_s: int | None,
        max_total_cost_usd: float | None,
        stall_timeout_s: int,
        poll_s: float,
        prior_parent_cost_usd: float,
    ) -> None:
        self.campaign_dir = campaign_dir
        self.meta_dir = meta_dir
        self.campaign_t0 = campaign_t0
        self.max_total_wall_s = max_total_wall_s
        self.max_total_cost_usd = max_total_cost_usd
        self.stall_timeout_s = stall_timeout_s
        self.poll_s = max(1.0, poll_s)
        self.prior_parent_cost_usd = prior_parent_cost_usd

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.tripped_reason: str | None = None
        self._wave_num = 0
        self._session_dir: Path | None = None
        self._container_name: str | None = None
        self._wave_t0 = 0.0

    def _log(self, msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} [watchdog] {msg}"
        with open(self.campaign_dir / "watchdog.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def _write_status(self, **extra: Any) -> None:
        snap = _ledger_snapshot(self.meta_dir / "ledger.json")
        sub_spent = 0.0
        bpath = self.meta_dir / "budget.json"
        if bpath.is_file():
            try:
                sub_spent = float(json.loads(bpath.read_text(encoding="utf-8")).get("spent_usd") or 0.0)
            except (OSError, json.JSONDecodeError):
                pass
        cur_parent_cost = 0.0
        if self._session_dir:
            mpath = self._session_dir / ".state" / "meta.json"
            if mpath.is_file():
                try:
                    cur_parent_cost = float(json.loads(mpath.read_text(encoding="utf-8")).get("cost_usd") or 0.0)
                except (OSError, json.JSONDecodeError):
                    pass
        payload = {
            "ts": round(time.time(), 1),
            "wave": self._wave_num,
            "elapsed_total_s": round(time.time() - self.campaign_t0, 1),
            "max_total_wall_s": self.max_total_wall_s,
            "est_total_cost_usd": round(self.prior_parent_cost_usd + cur_parent_cost + sub_spent, 6),
            "max_total_cost_usd": self.max_total_cost_usd,
            "ledger": snap,
            "tripped_reason": self.tripped_reason,
            **extra,
        }
        tmp = self.campaign_dir / "watchdog_status.json.tmp"
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.campaign_dir / "watchdog_status.json")

    def start_wave(self, wave_num: int, session_dir: Path, container_name: str | None) -> None:
        self._stop.clear()
        self.tripped_reason = None
        self._wave_num = wave_num
        self._session_dir = session_dir
        self._container_name = container_name
        self._wave_t0 = time.time()
        self._log(f"watching wave {wave_num} (container={container_name or 'local'})")
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop_wave(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def _kill_active(self, reason: str) -> None:
        self.tripped_reason = reason
        self._log(f"TRIPPED: {reason}")
        if self._container_name:
            _docker_force_kill(self._container_name)
        self._write_status(state="tripped", idle_s=None)

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_s):
            now_ts = time.time()
            total_elapsed = now_ts - self.campaign_t0

            # 1. Hard campaign wall-clock buzzer
            if self.max_total_wall_s is not None and total_elapsed >= self.max_total_wall_s + 90:
                self._kill_active(f"global wall-clock buzzer reached ({total_elapsed:.0f}s >= {self.max_total_wall_s}s)")
                return

            # 2. Heartbeat / stall detection across parent session, subagents, and shared ledger
            watch_paths = [self.meta_dir]
            if self._session_dir:
                watch_paths.extend([self._session_dir / "log", self._session_dir / "subagents"])
            last_hb = max(self._wave_t0, _latest_activity_mtime(watch_paths))
            idle_s = now_ts - last_hb

            # 3. Global cost ceiling check
            sub_spent = 0.0
            bpath = self.meta_dir / "budget.json"
            if bpath.is_file():
                try:
                    sub_spent = float(json.loads(bpath.read_text(encoding="utf-8")).get("spent_usd") or 0.0)
                except (OSError, json.JSONDecodeError):
                    pass
            cur_parent = 0.0
            if self._session_dir:
                mpath = self._session_dir / ".state" / "meta.json"
                if mpath.is_file():
                    try:
                        cur_parent = float(json.loads(mpath.read_text(encoding="utf-8")).get("cost_usd") or 0.0)
                    except (OSError, json.JSONDecodeError):
                        pass
            total_cost = self.prior_parent_cost_usd + cur_parent + sub_spent

            self._write_status(state="healthy", idle_s=round(idle_s, 1))

            if (self.max_total_cost_usd == 0.0 and total_cost > 1e-9) or (
                self.max_total_cost_usd is not None and self.max_total_cost_usd > 0.0 and total_cost >= self.max_total_cost_usd
            ):
                self._kill_active(f"global cost ceiling reached (${total_cost:.4f} / ${self.max_total_cost_usd:.4f})")
                return

            if idle_s >= self.stall_timeout_s:
                self._kill_active(f"heartbeat stalled for {idle_s:.0f}s (>= {self.stall_timeout_s}s)")
                return


def _is_campaign_complete(reply: str) -> bool:
    """Require the completion marker on its own standalone line so negations like 'No [CAMPAIGN_COMPLETE]' never trip."""
    for line in reply.splitlines():
        cleaned = line.strip().strip("`*_ ")
        if cleaned == CAMPAIGN_COMPLETE_MARKER:
            return True
    return False


def _compose_wave_prompt(
    cfg: CampaignConfig,
    wave_num: int,
    *,
    handoff_text: str,
    ledger_snap: dict[str, int],
    remaining_wall_s: float | None,
    remaining_cost_usd: float | None,
    goal_anchor: str = "",
    blackboard_digest: str = "",
) -> str:
    wall_label = "unlimited" if remaining_wall_s is None else f"{remaining_wall_s:.0f}s"
    cost_label = "unlimited" if remaining_cost_usd is None else f"USD {remaining_cost_usd:.4f}"
    bb_block = ("\n\n" + blackboard_digest.strip()) if blackboard_digest.strip() else ""
    if cfg.require_acceptance:
        cycle = str(wave_num) if cfg.max_waves is None else f"{wave_num} of {cfg.max_waves}"
        sec_ledger_note = ""
        if cfg.profile == "security":
            sec_ledger_note = (
                f"\nPersistent audit ledger (`$RILL_LEDGER_FILE`): {ledger_snap['shards']} covered shards, "
                f"{ledger_snap['verified']} verified, {ledger_snap['hypotheses']} hypotheses, "
                f"{ledger_snap['refuted']} refuted. Cross-cycle scratch dir: `$RILL_CAMPAIGN_SCRATCH`."
            )
        return (
            f"{goal_anchor or cfg.task}\n\n"
            f"Work cycle {cycle}. Remaining time {wall_label}, "
            f"remaining task budget {cost_label}. "
            "Work toward the approved objective. Respect its scope and ask for clarification when blocked. "
            f"Only include {CAMPAIGN_COMPLETE_MARKER} on its own line when the full objective is genuinely complete and ready for review. "
            f"If this cycle stops at a turn/time limit with work remaining, omit {CAMPAIGN_COMPLETE_MARKER} and summarize progress and remaining work so the next cycle continues."
            f"{sec_ledger_note}{bb_block}\n"
            f"Previous handoff:\n{handoff_text[-12000:]}"
        )
    wave_cap_str = (
        f"{cfg.wave_max_turns} turns / {cfg.wave_max_wall_s // 60} min"
        if (cfg.wave_max_turns is not None and cfg.wave_max_turns > 0)
        else f"{cfg.wave_max_wall_s // 60} min (unlimited turns; hand off whenever you want a fresh context)"
    )
    env_block = (
        "\n\n---\n"
        f"[Campaign Environment | Wave {wave_num} | Wave cap: {wave_cap_str} | "
        f"Remaining total budget: {wall_label}, {cost_label}]\n"
        "You have full autonomy over how you plan, audit, spawn sub-agents, verify, and pace this campaign. "
        "Your persistent shared blackboard (`blackboard` tool), project ledger (`$RILL_LEDGER_FILE`, inspect via `python3 -m rill.packs.security.tools ledger`), and persistent "
        "cross-wave scratch directory (`$RILL_CAMPAIGN_SCRATCH`) survive across waves (note: container `/tmp` is wiped between waves). "
        f"Current ledger: {ledger_snap['shards']} covered shards, {ledger_snap['verified']} verified, "
        f"{ledger_snap['hypotheses']} hypotheses, {ledger_snap['refuted']} refuted.\n"
        "- Whenever you finish a phase or want a fresh context window to continue, simply conclude your reply with a concise "
        "handoff summary (do NOT write the completion token unless finished).\n"
        f"- Only place `{CAMPAIGN_COMPLETE_MARKER}` on its own standalone line AFTER all requested on-disk deliverables have been "
        f"written and verified; if this wave hits its turn/wall limit before persisting files, omit `{CAMPAIGN_COMPLETE_MARKER}` "
        "so the next wave resumes with full disk state and tool access."
    )
    anchor_block = ("\n\n" + goal_anchor.strip()) if goal_anchor.strip() else ""
    if wave_num == 1 or not handoff_text.strip():
        return cfg.task.rstrip() + anchor_block + env_block + bb_block
    return (
        cfg.task.rstrip()
        + anchor_block
        + env_block
        + bb_block
        + "\n\n[Previous Wave Handoff Summary]\n"
        + handoff_text.strip()[:3500]
    )


def run_campaign(cfg: CampaignConfig) -> dict[str, Any]:
    """Execute a multi-wave autonomous campaign governed by a Sapper-v2-style Zero-Strategy Watchdog."""
    campaign_dir = Path(cfg.campaign_dir).resolve()
    campaign_dir.mkdir(parents=True, exist_ok=True)
    meta_dir = campaign_dir / "campaign_meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    scratch_dir = meta_dir / "scratch"
    scratch_dir.mkdir(parents=True, exist_ok=True)
    sessions_root = campaign_dir / "waves"
    sessions_root.mkdir(parents=True, exist_ok=True)

    host_ledger = meta_dir / "ledger.json"
    host_budget = meta_dir / "budget.json"
    host_goal = meta_dir / "goal.json"
    host_blackboard = meta_dir / "blackboard.json"
    host_surface_map = meta_dir / "surface_map.json"
    state_file = meta_dir / "campaign_state.json"
    PersistentProjectLedger(host_ledger)
    SharedBudgetPool(host_budget, max_subagents=cfg.max_subagents_total, max_total_cost_usd=cfg.max_total_cost_usd)
    blackboard_store = ExplorationGraphStore(host_blackboard)
    goal_store = GoalStore(
        host_goal,
        objective=cfg.task,
        constraints=cfg.goal_constraints,
        scope=cfg.goal_scope,
        criteria=cfg.goal_criteria,
    )

    t0 = time.time()
    wave_records: list[dict[str, Any]] = []
    handoff_text = ""
    total_parent_cost = 0.0
    elapsed_prior_s = 0.0
    start_wave = 1
    consecutive_bad_waves = 0
    consecutive_zero_delta = 0
    final_status = "completed_budget"
    stop_reason = ""

    if cfg.resume and state_file.is_file():
        try:
            st = json.loads(state_file.read_text(encoding="utf-8"))
            if not isinstance(st, dict) or not isinstance(st.get("waves", []), list):
                raise ValueError("checkpoint is not a JSON object with a waves list")
            wave_records = list(st.get("waves") or [])
            handoff_text = str(st.get("handoff_text") or "")
            total_parent_cost = float(st.get("total_parent_cost") or 0.0)
            elapsed_prior_s = float(st.get("elapsed_total_s") or 0.0)
            start_wave = int(st.get("last_completed_wave") or len(wave_records)) + 1
            consecutive_bad_waves = int(st.get("consecutive_bad_waves") or 0)
            consecutive_zero_delta = int(st.get("consecutive_zero_delta") or 0)
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            # Never silently reset progress on a corrupt checkpoint.
            raise ValueError(f"检查点文件损坏，拒绝静默重置：{state_file} ({exc})") from exc

    cycles = itertools.count(start_wave) if cfg.max_waves is None else range(start_wave, cfg.max_waves + 1)
    for wave_num in cycles:
        if cfg.cancel_event is not None and cfg.cancel_event.is_set():
            final_status = "cancelled"
            stop_reason = "user_requested"
            break
        elapsed_total = elapsed_prior_s + (time.time() - t0)
        remaining_wall = None if cfg.max_total_wall_s is None else cfg.max_total_wall_s - elapsed_total
        sub_spent = float(SharedBudgetPool(host_budget).stats().get("spent_usd") or 0.0)
        remaining_cost = (None if cfg.max_total_cost_usd is None else
                          cfg.max_total_cost_usd - (total_parent_cost + sub_spent))

        if remaining_wall is not None and remaining_wall < 90:
            final_status = "completed_wall_budget"
            stop_reason = f"remaining wall-clock time {remaining_wall:.0f}s < 90s"
            break
        if cfg.max_total_cost_usd == 0.0:
            if (total_parent_cost + sub_spent) > 1e-9:
                final_status = "completed_cost_budget"
                stop_reason = f"zero-budget ceiling exceeded (${total_parent_cost + sub_spent:.4f} > $0.00)"
                break
        elif remaining_cost is not None and remaining_cost <= 1e-9:
            final_status = "completed_cost_budget"
            stop_reason = f"global cost ceiling reached (${total_parent_cost + sub_spent:.4f} / ${cfg.max_total_cost_usd:.4f})"
            break

        before_snap = _ledger_snapshot(host_ledger)
        if wave_num > 1:
            blackboard_store.advance_round()
            blackboard_store.maintain_and_fold(min_cold_rounds=2, min_block_size=2)
        bb_before_nodes = int(blackboard_store.summary().get("total_nodes") or 0)
        bb_digest = blackboard_store.render_blackboard_digest(max_chars=2400)
        if cfg.event_bus is not None:
            cfg.event_bus.emit("wave.started", actor="system", payload={
                "wave": wave_num, "remaining_cost_usd": None if remaining_cost is None else round(remaining_cost, 6),
            })
        wave_wall_s = cfg.wave_max_wall_s if remaining_wall is None else int(min(cfg.wave_max_wall_s, remaining_wall))
        wave_sess = sessions_root / f"wave_{wave_num:02d}"
        wave_sess.mkdir(parents=True, exist_ok=True)

        goal_data = goal_store.load()
        use_anchor = bool(
            cfg.enable_goal_tool
            or int(goal_data.get("version", 1)) > 1
            or goal_data.get("criteria")
            or goal_data.get("constraints")
        )
        wave_prompt = _compose_wave_prompt(
            cfg,
            wave_num,
            handoff_text=handoff_text,
            ledger_snap=before_snap,
            remaining_wall_s=remaining_wall,
            remaining_cost_usd=remaining_cost,
            goal_anchor=(goal_store.render_prompt_anchor() if use_anchor else ""),
            blackboard_digest=bb_digest,
        )

        container_name = f"rill-camp-w{wave_num:02d}-{uuid.uuid4().hex[:6]}" if cfg.sandbox == "docker" else None
        extra_mounts = list(cfg.extra_mounts)
        wave_extra_env = dict(cfg.extra_env)
        if cfg.sandbox == "docker":
            extra_mounts.append(f"{meta_dir.resolve()}:/campaign_meta")
            shared_ledger: Any = PurePosixPath("/campaign_meta/ledger.json")
            shared_budget: Any = PurePosixPath("/campaign_meta/budget.json")
            wave_extra_env["RILL_CAMPAIGN_SCRATCH"] = "/campaign_meta/scratch"
        else:
            shared_ledger = host_ledger
            shared_budget = host_budget
            wave_extra_env["RILL_CAMPAIGN_SCRATCH"] = str(scratch_dir.resolve())

        watchdog = CampaignWatchdog(
            campaign_dir=campaign_dir,
            meta_dir=meta_dir,
            campaign_t0=t0,
            max_total_wall_s=cfg.max_total_wall_s,
            max_total_cost_usd=cfg.max_total_cost_usd,
            stall_timeout_s=cfg.stall_timeout_s,
            poll_s=cfg.watchdog_poll_s,
            prior_parent_cost_usd=total_parent_cost,
        )

        has_more_waves = cfg.max_waves is None or wave_num < cfg.max_waves
        has_turn_cap = cfg.wave_max_turns is not None and cfg.wave_max_turns > 0
        wall_forces_final = (
            remaining_wall is not None
            and (remaining_wall <= 180 or (not has_turn_cap and remaining_wall <= cfg.wave_max_wall_s + 120))
        )
        is_final_deadline_wave = (not has_more_waves) or wall_forces_final
        wave_settlement_scope = "task_deadline" if is_final_deadline_wave else "per_run_budget"
        wave_ab, _ = resolve_profile(
            cfg.profile,
            mode=cfg.mode,
            enable_subagent=(not cfg.enable_team_tool),
            max_subagents=cfg.max_subagents_total,
            max_total_cost_usd=cfg.max_total_cost_usd,
            overrides={
                "coverage_ledger": False,
                "verifier": (cfg.enable_verifier if cfg.profile == "security" else False),
                "context_pruner": (cfg.enable_context_pruner if cfg.profile == "security" else False),
                "max_subagent_depth": 1,
                "max_subagent_concurrency": cfg.max_subagent_concurrency,
                "stuck_hard_stop_nudges": cfg.stuck_hard_stop_nudges,
            },
        )
        spec = RunSpec(
            task=wave_prompt,
            workdir=Path(cfg.workdir),
            session_dir=wave_sess,
            mode=cfg.mode,
            provider_preset=cfg.provider_preset,
            config_home=cfg.config_home,
            model=cfg.model,
            reasoning_effort=cfg.reasoning_effort,
            max_turns=cfg.wave_max_turns,
            max_wall_s=wave_wall_s,
            max_cost_usd=remaining_cost,
            bash_timeout_s=45,
            subagent_timeout_s=300,
            sandbox=cfg.sandbox,
            docker_image=cfg.docker_image,
            docker_timeout_s=wave_wall_s + 180,
            docker_network=cfg.docker_network,
            docker_container_name=container_name,
            docker_egress_allowlist=cfg.docker_egress_allowlist,
            shared_ledger_path=shared_ledger,
            shared_budget_path=shared_budget,
            goal_path=(PurePosixPath("/campaign_meta/goal.json") if cfg.sandbox == "docker" else host_goal),
            blackboard_path=(PurePosixPath("/campaign_meta/blackboard.json") if cfg.sandbox == "docker" else host_blackboard),
            cached_surface_map_path=(PurePosixPath("/campaign_meta/surface_map.json") if cfg.sandbox == "docker" else host_surface_map),
            memory_path=(
                PurePosixPath("/campaign_meta/memory.json")
                if (cfg.sandbox == "docker" and cfg.memory_path is not None)
                else cfg.memory_path
            ),
            enable_goal_tool=cfg.enable_goal_tool,
            enable_team_tool=cfg.enable_team_tool,
            enable_blackboard_tool=True,
            settlement_enabled=cfg.settlement_enabled,
            settlement_max_turns=cfg.settlement_max_turns,
            settlement_scope=wave_settlement_scope,
            profile=cfg.profile,
            enable_extensions=cfg.enable_extensions,
            extra_mounts=extra_mounts,
            extra_env=wave_extra_env,
            features=wave_ab,
            task_id=cfg.task_id,
            event_bus=cfg.event_bus,
            cancel_event=cfg.cancel_event,
            on_runtime_ready=cfg.on_runtime_ready,
        )

        wall_label = "unlimited" if remaining_wall is None else f"{remaining_wall / 60:.1f}m"
        cost_label = "unlimited" if remaining_cost is None else f"${remaining_cost:.2f}"
        print(
            f"\n[campaign] === Starting Wave {wave_num} (wall_cap={wave_wall_s}s, rem_total={wall_label}, "
            f"rem_cost={cost_label}) ===",
            flush=True,
        )
        watchdog.start_wave(wave_num, wave_sess, container_name)
        try:
            res = run_agent(spec)
        finally:
            watchdog.stop_wave()

        after_snap = _ledger_snapshot(host_ledger)
        delta = _ledger_delta(before_snap, after_snap)
        reply = str(res.get("reply") or "")
        wave_status = str(res.get("status") or "error")
        if watchdog.tripped_reason:
            wave_status = "watchdog_tripped"

        # Parent-only cost from session meta (avoid double-counting shared subagent budget across waves)
        meta_file = wave_sess / ".state" / "meta.json"
        wave_parent_cost = 0.0
        if meta_file.is_file():
            try:
                wave_parent_cost = float(json.loads(meta_file.read_text(encoding="utf-8")).get("cost_usd") or 0.0)
            except (OSError, json.JSONDecodeError):
                pass
        total_parent_cost += wave_parent_cost
        sub_spent_now = float(SharedBudgetPool(host_budget).stats().get("spent_usd") or 0.0)
        cum_cost = round(total_parent_cost + sub_spent_now, 6)

        rec = {
            "wave": wave_num,
            "status": wave_status,
            "watchdog_tripped": watchdog.tripped_reason,
            "elapsed_s": res.get("elapsed_s"),
            "turns": res.get("turns"),
            "tool_calls": res.get("tool_calls"),
            "last_context_tokens": res.get("last_context_tokens"),
            "wave_parent_cost_usd": round(wave_parent_cost, 6),
            "cumulative_cost_usd": cum_cost,
            "ledger_delta": delta,
            "ledger_total": after_snap,
            "reply_len": len(reply),
        }
        wave_records.append(rec)
        if cfg.event_bus is not None:
            cfg.event_bus.emit(
                "wave.finished",
                actor="system",
                payload={"wave": wave_num, "status": wave_status, "turns": res.get("turns"), "cost_usd": res.get("cost_usd")},
            )
        (campaign_dir / f"wave_{wave_num:02d}_reply.md").write_text(reply, encoding="utf-8")
        if reply.strip():
            handoff_text = reply
            (campaign_dir / "handoff_latest.md").write_text(reply, encoding="utf-8")
        elif watchdog.tripped_reason:
            handoff_text = (
                f"Previous wave {wave_num} was terminated by Watchdog ({watchdog.tripped_reason}). "
                "Inspect `$RILL_LEDGER_FILE` via `python3 -m rill.packs.security.tools ledger` and continue on a fresh approach."
            )

        (campaign_dir / "campaign_progress.json").write_text(
            json.dumps({"waves": wave_records, "cumulative_cost_usd": cum_cost}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        checkpoint_tmp = state_file.with_suffix(".json.tmp")
        checkpoint_tmp.write_text(
            json.dumps(
                {
                    "last_completed_wave": wave_num,
                    "total_parent_cost": round(total_parent_cost, 6),
                    "elapsed_total_s": round(elapsed_prior_s + (time.time() - t0), 2),
                    "handoff_text": handoff_text,
                    "goal_version": goal_store.load().get("version", 1),
                    "consecutive_bad_waves": consecutive_bad_waves,
                    "consecutive_zero_delta": consecutive_zero_delta,
                    "waves": wave_records,
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        checkpoint_tmp.replace(state_file)
        print(
            f"[campaign] Wave {wave_num} ended: status={wave_status} turns={rec['turns']} "
            f"elapsed={rec['elapsed_s']}s cum_cost=${cum_cost:.4f} delta={delta}",
            flush=True,
        )

        # Model-driven completion trigger (strict standalone line check)
        if (cfg.cancel_event is not None and cfg.cancel_event.is_set()) or wave_status in ("cancelled", "stopped"):
            final_status = "cancelled"
            stop_reason = "user_requested"
            break
        if cfg.require_acceptance:
            current = goal_store.load()
            if current["status"] in ("blocked", "needs_clarification", "proposed_revision"):
                final_status = current["status"]
                stop_reason = current.get("status_reason") or final_status
                break
            if current["version"] != goal_data["version"]:
                # The worker was given an older objective. Let the next cycle read the revision.
                handoff_text = "Goal revised during execution. Recheck the latest objective and deliverables."
                reply = ""
            elif _is_campaign_complete(reply):
                verification = evaluate_deliverables(
                    Path(cfg.workdir), [_criterion_definition(c).to_acceptance_check()
                                        for c in current.get("criteria", [])] or cfg.acceptance_checks,
                )
                if verification.status not in ("passed", "needs_human"):
                    handoff_text += "\nDelivery check failed. Correct before finishing: " + str(verification.checks)
                    if cfg.event_bus:
                        cfg.event_bus.emit("goal.criterion_failed", payload=verification.to_dict())
                    reply = ""
        if _is_campaign_complete(reply):
            final_status = "completed_by_model"
            stop_reason = f"model emitted {CAMPAIGN_COMPLETE_MARKER} on wave {wave_num}"
            break

        # A global refusal cannot be fixed by starting a fresh, unbounded wave.
        if wave_status == "stopped_max_cost" or res.get("stop_reason") == "budget_exhausted":
            final_status = "completed_cost_budget"
            stop_reason = res.get("stop_reason") or "budget_exhausted"
            break

        # Watchdog cross-wave circuit breakers (prevent multi-hour runaway loops)
        bb_after_nodes = int(blackboard_store.summary().get("total_nodes") or 0)
        any_ledger_progress = (sum(delta.values()) > 0) or (bb_after_nodes > bb_before_nodes)
        is_bad_wave = wave_status in ("stopped_stuck_loop", "watchdog_tripped", "error", "timeout")

        if is_bad_wave and not any_ledger_progress:
            consecutive_bad_waves += 1
        else:
            consecutive_bad_waves = 0

        if not any_ledger_progress and len(reply.strip()) < 300:
            consecutive_zero_delta += 1
        elif not any_ledger_progress and is_bad_wave:
            consecutive_zero_delta += 1
        else:
            consecutive_zero_delta = 0

        if watchdog.tripped_reason and "cost ceiling" in watchdog.tripped_reason:
            final_status = "completed_cost_budget"
            stop_reason = watchdog.tripped_reason
            break
        if watchdog.tripped_reason and "wall-clock buzzer" in watchdog.tripped_reason:
            final_status = "completed_wall_budget"
            stop_reason = watchdog.tripped_reason
            break
        if consecutive_bad_waves >= cfg.max_consecutive_bad_waves:
            final_status = "aborted_watchdog_loop"
            stop_reason = f"{consecutive_bad_waves} consecutive stalled/stuck/error waves with zero ledger progress"
            break
        if consecutive_zero_delta >= cfg.max_consecutive_zero_delta_waves:
            final_status = "aborted_watchdog_no_progress"
            stop_reason = f"{consecutive_zero_delta} consecutive waves with zero progress"
            break

    total_elapsed = round(elapsed_prior_s + (time.time() - t0), 2)
    final_snap = _ledger_snapshot(host_ledger)
    final_sub_spent = float(SharedBudgetPool(host_budget).stats().get("spent_usd") or 0.0)
    final_cost = round(total_parent_cost + final_sub_spent, 6)
    gdata = goal_store.load()
    effective_checks = cfg.acceptance_checks
    if gdata.get("criteria"):
        effective_checks = [_criterion_definition(c).to_acceptance_check() for c in gdata["criteria"]]
    acceptance = evaluate_deliverables(Path(cfg.workdir), effective_checks)
    model_claim = "completed" if final_status == "completed_by_model" else "handoff"
    outcome = RunOutcome(
        stop_reason=final_status,
        model_claim=model_claim,
        acceptance=acceptance,
    )

    summary = {
        "status": final_status,
        "stop_reason": stop_reason,
        "outcome": outcome.to_dict(),
        "goal_summary": goal_store.summary(),
        "effective_config": {
            "profile": cfg.profile,
            "settlement_enabled": cfg.settlement_enabled,
            "settlement_max_turns": cfg.settlement_max_turns,
            "enable_goal_tool": cfg.enable_goal_tool,
            "enable_team_tool": cfg.enable_team_tool,
            "max_waves": cfg.max_waves,
            "max_total_wall_s": cfg.max_total_wall_s,
            "max_total_cost_usd": cfg.max_total_cost_usd,
            "wave_max_turns": cfg.wave_max_turns,
            "wave_max_wall_s": cfg.wave_max_wall_s,
            "airgap": cfg.docker_egress_allowlist is not None,
        },
        "waves_run": len(wave_records),
        "total_elapsed_s": total_elapsed,
        "total_cost_usd": final_cost,
        "ledger_final": final_snap,
        "blackboard_final": blackboard_store.summary(),
        "waves": wave_records,
        "campaign_dir": str(campaign_dir),
    }
    (campaign_dir / "campaign_summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return summary
