"""Shared Application Service (`RillService`) for CLI and Workbench UI.

Coordinates unified configuration, provider/budget pre-validation, formal task lifecycle
transitions, structured `events.jsonl` emission, live & cross-process cancellation with
executor acknowledgement, goal approval/revisions with synchronized lifecycle updates,
and live `team.steer` control — without introducing any web/UI dependency.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from rill.campaign import CampaignConfig, run_campaign
from rill.config.settings import resolve_config
from rill.core.events import EventBus, EventSubscriber
from rill.core.goal import GoalCriterion, GoalStore, _criterion_definition
from rill.core.outcome import evaluate_deliverables
from rill.core.lifecycle import (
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
from rill.profiles import resolve_profile
from rill.runner import RunSpec, _resolve_provider_bundle, run_agent
from rill.service.store import TaskRegistryStore

_COMPLETED_RAW_STATUSES: frozenset[str] = frozenset({
    "done",
    "replied",
    "idle",
    "completed",
    "completed_by_model",
})

_LIMIT_STOPPED_RAW_STATUSES: frozenset[str] = frozenset({
    "stopped_max_turns",
    "stopped_max_cost",
    "stopped_max_wall",
    "completed_budget",
    "completed_cost_budget",
    "completed_wall_budget",
})

_FAILED_RAW_STATUSES: frozenset[str] = frozenset({
    "error",
    "timeout",
    "failed",
    "stopped_stuck_loop",
    "stopped_usage_limit",
    "stopped_refusal",
    "watchdog_tripped",
    "aborted_watchdog_loop",
    "aborted_watchdog_no_progress",
})

_LIMIT_STOP_REASONS: frozenset[str] = frozenset({
    "max_turns",
    "max_cost",
    "max_wall",
    "budget_exhausted",
})

# Autonomous cancellation reasons that mean "interrupted, resume later" rather than "stop".
_PAUSING_CANCEL_REASONS: frozenset[str] = frozenset({"user_pause", "worker_shutdown"})

_FAILED_STOP_REASONS: frozenset[str] = frozenset({
    "stuck_loop",
    "error",
    "timeout",
    "usage_limit",
    "refusal",
    "watchdog_tripped",
})


def classify_terminal_status(
    *,
    raw_status: str,
    goal_status: str = "",
    stop_reason: str = "",
    cancelled: bool = False,
) -> tuple[str, str]:
    """Map raw runtime/campaign exit status into `(lifecycle_status, terminal_event)`.

    Uses an explicit allowlist for `completed` so resource limits (turns/cost/wall),
    watchdog aborts, stuck circuit breakers, and unknown statuses are NEVER falsely
    classified as `completed`.
    """
    raw = str(raw_status or "").strip().lower()
    goal_st = str(goal_status or "").strip().lower()
    reason = str(stop_reason or "").strip().lower()

    if cancelled or raw in ("cancelled", "stopped"):
        return "stopped", "task.stopped"
    if raw in _FAILED_RAW_STATUSES or raw.startswith(("aborted_", "watchdog_")):
        return "failed", "task.failed"
    if raw in _LIMIT_STOPPED_RAW_STATUSES:
        return "stopped", "task.stopped"
    if goal_st == "blocked":
        return "blocked", "task.status_changed"
    if goal_st in ("proposed_revision", "needs_clarification"):
        return "waiting_approval", "task.status_changed"
    if reason in _FAILED_STOP_REASONS:
        return "failed", "task.failed"
    if reason in _LIMIT_STOP_REASONS:
        return "stopped", "task.stopped"
    if raw in _COMPLETED_RAW_STATUSES:
        return "completed", "task.completed"
    if raw.startswith("stopped_"):
        return "stopped", "task.stopped"
    return "failed", "task.failed"


@dataclass
class TaskRequest:
    task: str
    workdir: Path
    kind: str = "run"  # "run" | "campaign"
    title: str = ""
    session_dir: Path | None = None
    out_dir: Path | None = None  # campaign_dir when kind == "campaign"
    profile: str | None = None
    mode: str | None = None
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    sandbox: str | None = None
    docker_image: str | None = None
    airgap: bool | None = None
    egress_allow: list[str] = field(default_factory=list)
    extra_mounts: list[str] = field(default_factory=list)
    shell: str | None = None
    max_turns: int | None = None
    # Omitted/null inherits existing defaults. Only an explicit opt-in removes a task cap.
    max_wall_s: int | Literal["unlimited"] | None = None
    max_total_cost: float | Literal["unlimited"] | None = None
    max_subagents: int = 8
    enable_subagent: bool = False
    enable_goal_tool: bool | None = None
    enable_team_tool: bool | None = None
    settlement_enabled: bool | None = None
    settlement_max_turns: int = 4
    memory_path: Path | None = None
    feature_overrides: dict[str, bool] = field(default_factory=dict)
    # Campaign-specific
    wave_max_wall_s: int = 3600
    wave_max_turns: int | None = None
    max_waves: int | Literal["unlimited"] = 24
    stall_timeout_s: int = 600
    stuck_hard_stop: int = 4
    resume: bool = False
    interaction_mode: str | None = None
    source_chat_id: str | None = None
    deliverable: str | None = None
    acceptance: str = "human_review"
    delivery_checks: list[dict[str, Any]] | None = None
    enable_extensions: bool = True


def _delivery_criteria(req: TaskRequest, workdir: Path) -> list[GoalCriterion]:
    """Validate persisted requests as well as the HTTP representation."""
    checks = req.delivery_checks
    if checks is None:
        checks = [{"kind": req.acceptance, "path": req.deliverable}]
    elif req.deliverable or req.acceptance != "human_review":
        raise ValueError("请勿混用单项验收与组合验收。")
    if not isinstance(checks, list) or not checks:
        raise ValueError("至少选择一项验收条件。")
    criteria = []
    allowed = {"kind", "path", "required_keys", "nonempty_list_keys", "min_items", "min_bytes"}
    for i, check in enumerate(checks, 1):
        if not isinstance(check, dict) or check.keys() - allowed:
            raise ValueError("未知验收参数。")
        kind = check.get("kind")
        if kind not in ("file_nonempty", "json_valid", "json_schema", "junit_passed", "human_review"):
            raise ValueError("Unknown acceptance check")
        key = "delivery" if i == 1 else f"delivery-{i}"
        if kind == "human_review":
            if any(v is not None for k, v in check.items() if k != "kind"):
                raise ValueError("人工验收不接受文件参数。")
            criteria.append(GoalCriterion(key, "User review", kind=kind))
            continue
        path = check.get("path")
        if (not isinstance(path, str) or not path.strip() or Path(path.strip()).is_absolute()
                or not (workdir / path.strip()).resolve().is_relative_to(workdir.resolve())):
            raise ValueError("请指定工作区内的交付文件相对路径。")
        keys = check.get("required_keys", [])
        lists = check.get("nonempty_list_keys", [])
        if any(not isinstance(group, list) or any(not isinstance(k, str) or not k.strip() for k in group)
               for group in (keys, lists)):
            raise ValueError("字段名和测试名称不能为空。")
        size, count = check.get("min_bytes", 1), check.get("min_items", 0)
        if type(size) is not int or type(count) is not int or size < 1 or count < 0:
            raise ValueError("验收数量与文件大小必须是有效整数。")
        details = [kind, f">= {size} bytes"]
        if kind == "json_schema":
            if not (keys or lists or count) or (keys and count and not lists):
                raise ValueError("请声明必填字段或数组要求。对象中的数组须指定字段名。")
            if keys:
                details.append(f"required keys {keys}")
            if lists or count:
                details.append(f"arrays {lists or 'at root'} >= {max(1, count)} items each")
        elif kind == "junit_passed":
            if lists or count:
                raise ValueError("JUnit 不接受 JSON 数组参数。")
            details.append("JUnit XML with all cases passing, no skips")
            if keys:
                details.append(f"required test names {keys}")
        elif keys or lists or count:
            raise ValueError("JSON 字段和数量要求仅适用于结构检查。")
        criteria.append(GoalCriterion(key, ", ".join(details), kind=kind, path=path.strip(),
                                      required_keys=keys, nonempty_list_keys=lists, min_bytes=size,
                                      min_items=count))
    return criteria


class _ActiveHandle:
    def __init__(
        self,
        *,
        task_id: str,
        lifecycle: TaskLifecycleStore,
        bus: EventBus,
        cancel_path: Path,
    ) -> None:
        self.task_id = task_id
        self.lifecycle = lifecycle
        self.bus = bus
        self.cancel_path = cancel_path
        self.cancel_event = threading.Event()
        self.cancel_reason: str = ""
        self.cancel_cb: Callable[[], None] | None = None
        self.team_manager: Any = None
        self.agent: Any = None
        self.inbox_lock = threading.RLock()
        self.thread: threading.Thread | None = None
        self.result: dict[str, Any] | None = None
        self.error: str | None = None
        self._signal_lock = threading.Lock()
        self._cancel_cb_invoked = False
        self._team_shutdown_invoked = False

    def trigger_live_cancel(self, reason: str = "") -> bool:
        """Signal the in-process runtime/team once; safe to call from multiple threads."""
        if reason and not self.cancel_reason:
            self.cancel_reason = reason
        self.cancel_event.set()
        signaled = False
        with self._signal_lock:
            cb = self.cancel_cb if not self._cancel_cb_invoked else None
            if cb is not None:
                self._cancel_cb_invoked = True
            tm = self.team_manager if not self._team_shutdown_invoked else None
            if tm is not None:
                self._team_shutdown_invoked = True
        if cb is not None:
            signaled = True
            try:
                cb()
            except Exception:
                pass
        if tm is not None:
            signaled = True
            try:
                tm.shutdown_all()
            except Exception:
                pass
        return signaled


@dataclass
class _PreparedTaskPlan:
    req: TaskRequest
    task_id: str
    is_resume: bool
    sess_dir: Path
    meta_dir: Path
    state_path: Path
    events_path: Path
    goal_path: Path
    exec_cfg: RunSpec | CampaignConfig
    meta: dict[str, Any]
    title: str


def _stage_label(rec: Any, recovery_view: dict[str, Any]) -> str:
    """Human-readable current stage derived only from persisted lifecycle + checkpoint data."""
    status = str(getattr(rec, "status", "unknown"))
    checkpoint = recovery_view.get("checkpoint") or {}
    waves = int(checkpoint.get("waves") or 0)
    last_wave = int(checkpoint.get("last_completed_wave") or 0)
    if status == "pending":
        return "排队等待执行"
    if status == "running":
        if getattr(rec, "kind", "run") == "campaign":
            return f"执行中 · 已完成 {last_wave} 个周期" if waves else "执行中 · 首个周期"
        return "执行中"
    if status == "settling":
        return "收尾与验收检查"
    if status == "waiting_approval":
        return "等待用户验收"
    if status == "paused":
        category = recovery_view.get("category")
        if recovery_view.get("auto_retry"):
            return "异常暂停 · 等待自动重试"
        return f"已暂停（{category}）"
    if status == "stopped":
        return "用户已停止"
    labels = {"completed": "已完成", "failed": "失败", "blocked": "受阻"}
    return labels.get(status, status)


class RillService:
    """Application facade shared by CLI (`rill run/campaign/tasks`) and Workbench UI."""

    def __init__(
        self,
        *,
        home: Path | None = None,
        run_executor: Callable[[RunSpec], dict[str, Any]] | None = None,
        campaign_executor: Callable[[CampaignConfig], dict[str, Any]] | None = None,
    ) -> None:
        self.store = TaskRegistryStore(home=home)
        self._run_executor = run_executor or run_agent
        self._campaign_executor = campaign_executor or run_campaign
        self._lock = threading.Lock()
        self._active: dict[str, _ActiveHandle] = {}

    def _get_event_bus(self, task_id: str, events_path: Path | None = None) -> EventBus:
        with self._lock:
            h = self._active.get(task_id)
        if h is not None:
            return h.bus
        if events_path is None:
            entry = self.store.get_entry(task_id)
            if not entry or not entry.get("events_path"):
                raise KeyError(f"Unknown task_id: {task_id!r}")
            events_path = Path(entry["events_path"])
        return EventBus.for_path(events_path, task_id=task_id)

    def _resolve_budget_cap(
        self,
        explicit: float | None,
        cfg_bundle: dict[str, Any],
        *,
        fallback: float,
        is_campaign: bool,
    ) -> float:
        cfg_vals = cfg_bundle["values"]
        cfg_sources = cfg_bundle["sources"]
        if explicit is not None:
            val = float(explicit)
        elif not is_campaign or cfg_sources.get("max_total_cost_usd") != "default":
            raw = cfg_vals.get("max_total_cost_usd")
            val = float(fallback) if raw is None else float(raw)
        else:
            val = float(fallback)
        if val < 0.0:
            raise ValueError("Budget cap cannot be negative")
        return val

    def _validate_provider_config(self, exec_cfg: RunSpec | CampaignConfig) -> None:
        if isinstance(exec_cfg, RunSpec):
            _resolve_provider_bundle(exec_cfg)
            return
        probe_feat, _ = resolve_profile(
            exec_cfg.profile,
            mode=exec_cfg.mode,
            max_total_cost_usd=exec_cfg.max_total_cost_usd,
        )
        _resolve_provider_bundle(
            RunSpec(
                task=exec_cfg.task,
                workdir=exec_cfg.workdir,
                mode=exec_cfg.mode,
                provider_preset=exec_cfg.provider_preset,
                config_home=exec_cfg.config_home,
                model=exec_cfg.model,
                max_cost_usd=exec_cfg.max_total_cost_usd,
                features=probe_feat,
                profile=exec_cfg.profile,
            )
        )

    def build_run_spec(
        self,
        req: TaskRequest,
        *,
        task_id: str,
        session_dir: Path,
        event_bus: EventBus | None = None,
        cancel_event: threading.Event | None = None,
        on_runtime_ready: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[RunSpec, dict[str, Any]]:
        workdir = Path(req.workdir).resolve()
        cfg_bundle = resolve_config(workspace=workdir, home=self.store.home)
        cfg = cfg_bundle["values"]
        profile_name = req.profile or str(cfg.get("profile") or "security")
        mode = req.mode or str(cfg.get("mode") or "audit")
        default_model = str(cfg.get("default_model") or "deepseek")
        provider_preset = req.provider or (None if req.model else default_model)
        sandbox = req.sandbox or str(cfg.get("sandbox") or "local")
        docker_image = req.docker_image or str(cfg.get("docker_image") or "rill-sandbox:latest")
        airgap = bool(req.airgap if req.airgap is not None else cfg.get("airgap", False))
        raw_turns = req.max_turns if req.max_turns is not None else cfg.get("max_turns")
        max_turns = int(raw_turns) if raw_turns is not None else 30
        max_cost = self._resolve_budget_cap(req.max_total_cost, cfg_bundle, fallback=0.40, is_campaign=False)

        feat, _ = resolve_profile(
            profile_name,
            mode=mode,
            enable_subagent=req.enable_subagent,
            max_subagents=req.max_subagents,
            max_total_cost_usd=max_cost,
        )
        for k, v in (req.feature_overrides or {}).items():
            if v and hasattr(feat, k):
                setattr(feat, k, True)

        spec = RunSpec(
            task=req.task,
            followup_message=req.task if req.interaction_mode == "chat" else None,
            workdir=workdir,
            session_dir=session_dir,
            mode=mode,
            provider_preset=provider_preset,
            config_home=self.store.home,
            model=req.model,
            reasoning_effort=req.effort or str(cfg.get("effort") or "medium"),
            max_turns=max_turns,
            max_wall_s=req.max_wall_s,
            max_cost_usd=max_cost,
            sandbox=sandbox,
            docker_image=docker_image,
            docker_egress_allowlist=(req.egress_allow if (airgap or req.egress_allow) else None),
            extra_mounts=list(req.extra_mounts or []),
            shell=req.shell,
            features=feat,
            enable_goal_tool=bool(req.enable_goal_tool if req.enable_goal_tool is not None else cfg.get("goal_tool", True)),
            enable_team_tool=bool(req.enable_team_tool if req.enable_team_tool is not None else cfg.get("team_tool", False)),
            settlement_enabled=bool(req.settlement_enabled if req.settlement_enabled is not None else cfg.get("settlement", True)),
            settlement_max_turns=req.settlement_max_turns,
            memory_path=req.memory_path,
            profile=profile_name,
            enable_extensions=req.enable_extensions,
            task_id=task_id,
            event_bus=event_bus,
            cancel_event=cancel_event,
            on_runtime_ready=on_runtime_ready,
        )
        meta = {
            "profile": profile_name,
            "mode": mode,
            "provider_alias": provider_preset or "",
            "model_id": req.model or "",
            "sandbox": sandbox,
            "airgap": airgap,
            "max_cost_usd": max_cost,
        }
        return spec, meta

    def build_campaign_config(
        self,
        req: TaskRequest,
        *,
        task_id: str,
        campaign_dir: Path,
        event_bus: EventBus | None = None,
        cancel_event: threading.Event | None = None,
        on_runtime_ready: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[CampaignConfig, dict[str, Any]]:
        workdir = Path(req.workdir).resolve()
        cfg_bundle = resolve_config(workspace=workdir, home=self.store.home)
        cfg = cfg_bundle["values"]
        profile_name = req.profile or str(cfg.get("profile") or "security")
        mode = req.mode or str(cfg.get("mode") or "audit")
        default_model = str(cfg.get("default_model") or "deepseek")
        provider_preset = req.provider or (None if req.model else default_model)
        sandbox = req.sandbox or str(cfg.get("sandbox") or "local")
        docker_image = req.docker_image or str(cfg.get("docker_image") or "rill-sandbox:latest")
        airgap = bool(req.airgap if req.airgap is not None else (bool(req.egress_allow) or cfg.get("airgap", False)))
        max_cost = (None if req.max_total_cost == "unlimited" else
                    self._resolve_budget_cap(req.max_total_cost, cfg_bundle, fallback=2.50, is_campaign=True))
        max_waves = None if req.max_waves == "unlimited" else req.max_waves
        wall = None if req.max_wall_s == "unlimited" else req.max_wall_s
        if req.max_wall_s is None:
            wall = 18000
        automatic = req.interaction_mode == "autonomous"
        if automatic and ((max_cost is not None and not math.isfinite(max_cost)) or
                          (max_waves is not None and max_waves < 1) or
                          (wall is not None and wall < 90) or
                          (req.wave_max_turns is not None and req.wave_max_turns < 1)):
            raise ValueError("请设置有效的预算、至少一个周期、每周期至少一轮、至少 90 秒，或选择不限。")
        criteria = _delivery_criteria(req, workdir) if automatic else None

        ccfg = CampaignConfig(
            require_acceptance=automatic,
            goal_criteria=criteria,
            task=req.task,
            workdir=workdir,
            campaign_dir=campaign_dir,
            mode=mode,
            provider_preset=provider_preset,
            config_home=self.store.home,
            model=req.model,
            reasoning_effort=req.effort or str(cfg.get("effort") or "medium"),
            sandbox=sandbox,
            docker_image=docker_image,
            docker_egress_allowlist=(list(req.egress_allow or []) if airgap else None),
            extra_mounts=list(req.extra_mounts or []),
            max_total_wall_s=wall,
            max_total_cost_usd=max_cost,
            wave_max_wall_s=req.wave_max_wall_s,
            wave_max_turns=req.wave_max_turns,
            max_waves=max_waves,
            stall_timeout_s=req.stall_timeout_s,
            max_subagents_total=req.max_subagents,
            stuck_hard_stop_nudges=req.stuck_hard_stop,
            resume=req.resume,
            enable_goal_tool=bool(req.enable_goal_tool if req.enable_goal_tool is not None else True),
            enable_team_tool=bool(req.enable_team_tool if req.enable_team_tool is not None else False),
            settlement_enabled=bool(req.settlement_enabled if req.settlement_enabled is not None else True),
            settlement_max_turns=req.settlement_max_turns,
            profile=profile_name,
            enable_extensions=req.enable_extensions,
            memory_path=req.memory_path,
            task_id=task_id,
            event_bus=event_bus,
            cancel_event=cancel_event,
            on_runtime_ready=on_runtime_ready,
        )
        return ccfg, {
            "profile": profile_name,
            "mode": mode,
            "provider_alias": provider_preset or "",
            "model_id": req.model or "",
            "sandbox": sandbox,
            "airgap": airgap,
            "max_cost_usd": max_cost,
        }

    def _prepare_task_plan(
        self,
        req: TaskRequest,
        *,
        prevalidate_provider: bool = False,
    ) -> _PreparedTaskPlan:
        """Pure validation and planning step with zero disk, registry, or active-handle side effects."""
        if req.interaction_mode not in (None, "chat", "autonomous"):
            raise ValueError("Unknown interaction mode")
        if req.interaction_mode != "autonomous" and "unlimited" in (
            req.max_wall_s, req.max_waves, req.max_total_cost
        ):
            raise ValueError("不限选项仅适用于自动化任务。")
        if req.interaction_mode and not req.task.strip():
            raise ValueError("请输入消息或任务目标。")
        if req.interaction_mode == "chat" and (req.kind != "run" or req.resume):
            raise ValueError("Chat requires a new run. Continue an existing chat via messages.")
        if req.interaction_mode == "autonomous":
            if req.kind != "campaign":
                raise ValueError("Autonomous tasks require kind=campaign")
            if req.source_chat_id:
                source = self.store.get_record(req.source_chat_id)
                if source is None or source.kind != "run" or Path(source.workdir).resolve() != req.workdir.resolve():
                    raise ValueError("请选择同一工作区内的源会话。")
        elif req.delivery_checks is not None:
            raise ValueError("组合验收仅适用于自动化任务。")
        elif req.source_chat_id:
            raise ValueError("Only automated tasks can reference a chat")
        meta_subdir = "campaign_meta" if req.kind == "campaign" else "rill_meta"
        explicit_dir = req.out_dir if req.kind == "campaign" else req.session_dir
        is_resume = False

        if req.resume:
            if explicit_dir is None:
                raise ValueError("--resume requires an explicit output/session directory containing an existing task.")
            sess_dir = Path(explicit_dir).resolve()
            meta_dir = sess_dir / meta_subdir
            state_path = meta_dir / "task_state.json"
            checkpoint = meta_dir / "campaign_state.json"
            has_checkpoint = req.kind == "campaign" and checkpoint.is_file()
            if state_path.is_file():
                existing = TaskLifecycleStore(state_path).load()
                if existing.status == "completed":
                    raise ValueError(
                        f"Task {existing.task_id!r} in {sess_dir} is already completed and cannot be resumed."
                    )
                if existing.status in ("running", "settling"):
                    raise ValueError(
                        f"Task {existing.task_id!r} in {sess_dir} is currently active ({existing.status})."
                    )
                if existing.interaction_mode != req.interaction_mode:
                    raise ValueError("Cannot change interaction mode while resuming")
                task_id = existing.task_id
                is_resume = True
            elif has_checkpoint:
                # Older campaigns predate lifecycle records. Import an existing checkpoint only.
                task_id = new_task_id("camp")
            else:
                raise ValueError(f"--resume found no task state or campaign checkpoint in {sess_dir}.")

            if has_checkpoint:
                # Reject torn checkpoints before creating or updating lifecycle records.
                try:
                    data = json.loads(checkpoint.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise ValueError(f"--resume 失败：检查点损坏，无法恢复：{checkpoint} ({exc})") from exc
                waves = data.get("waves") if isinstance(data, dict) else None
                if not isinstance(waves, list) or not all(isinstance(w, dict) for w in waves):
                    raise ValueError(f"--resume 失败：检查点格式无效，无法恢复：{checkpoint}")
        else:
            task_id = new_task_id("camp" if req.kind == "campaign" else "run")
            sess_dir = Path(explicit_dir).resolve() if explicit_dir is not None else (self.store.tasks_root / task_id)
            meta_dir = sess_dir / meta_subdir
            state_path = meta_dir / "task_state.json"
            if state_path.is_file():
                existing_id = "unknown"
                try:
                    existing_id = TaskLifecycleStore(state_path).load().task_id
                except Exception:
                    pass
                raise ValueError(
                    f"Output directory {sess_dir} already contains task {existing_id!r}; "
                    "pass --resume to continue it or choose a different output directory."
                )

        events_path = meta_dir / "events.jsonl"
        goal_path = meta_dir / "goal.json"

        if req.kind == "campaign":
            exec_cfg, meta = self.build_campaign_config(req, task_id=task_id, campaign_dir=sess_dir)
        else:
            exec_cfg, meta = self.build_run_spec(req, task_id=task_id, session_dir=sess_dir)

        if prevalidate_provider:
            self._validate_provider_config(exec_cfg)

        title = req.title.strip() or f"{Path(req.workdir).resolve().name} ({meta['mode']})"
        return _PreparedTaskPlan(
            req=req,
            task_id=task_id,
            is_resume=is_resume,
            sess_dir=sess_dir,
            meta_dir=meta_dir,
            state_path=state_path,
            events_path=events_path,
            goal_path=goal_path,
            exec_cfg=exec_cfg,
            meta=meta,
            title=title,
        )

    def _commit_task_context(self, plan: _PreparedTaskPlan, *, queued: bool = False) -> tuple[str, _ActiveHandle, RunSpec | CampaignConfig]:
        """Materialize task directories, lifecycle store, EventBus, registry entry, and active handle."""
        plan.sess_dir.mkdir(parents=True, exist_ok=True)
        plan.meta_dir.mkdir(parents=True, exist_ok=True)
        bus = EventBus.for_path(plan.events_path, task_id=plan.task_id)
        cancel_path = cancel_request_path_for(plan.state_path)

        if plan.is_resume:
            if not queued:
                clear_cancel_request(cancel_path)
            lifecycle = TaskLifecycleStore(plan.state_path)
            rec = lifecycle.load()
        else:
            rec = TaskRecord(
                task_id=plan.task_id,
                kind=plan.req.kind,
                interaction_mode=plan.req.interaction_mode,
                source_chat_id=plan.req.source_chat_id,
                title=plan.title,
                objective=plan.req.task,
                workdir=str(Path(plan.req.workdir).resolve()),
                session_dir=str(plan.sess_dir),
                profile=plan.meta["profile"],
                mode=plan.meta["mode"],
                provider_alias=plan.meta["provider_alias"],
                model_id=plan.meta["model_id"],
                sandbox=plan.meta["sandbox"],
                airgap=plan.meta["airgap"],
                max_cost_usd=plan.meta["max_cost_usd"],
                status="pending",
            )
            if plan.req.interaction_mode == "autonomous" and isinstance(plan.exec_cfg, CampaignConfig):
                rec.summary["automation_limits"] = {
                    "max_wall_s": plan.exec_cfg.max_total_wall_s,
                    "max_waves": plan.exec_cfg.max_waves,
                    "wave_max_turns": plan.exec_cfg.wave_max_turns,
                }
            if plan.req.interaction_mode == "chat" and isinstance(plan.exec_cfg, RunSpec):
                spec = plan.exec_cfg
                rec.summary["chat_settings"] = {
                    "effort": spec.reasoning_effort,
                    "max_turns": spec.max_turns,
                    "max_wall_s": spec.max_wall_s,
                    "enable_goal_tool": spec.enable_goal_tool,
                    "enable_team_tool": spec.enable_team_tool,
                    "settlement_enabled": spec.settlement_enabled,
                    "settlement_max_turns": spec.settlement_max_turns,
                    "enable_subagent": plan.req.enable_subagent,
                    "max_subagents": plan.req.max_subagents,
                }
            lifecycle = TaskLifecycleStore(plan.state_path, initial=rec)

        handle = _ActiveHandle(
            task_id=plan.task_id,
            lifecycle=lifecycle,
            bus=bus,
            cancel_path=cancel_path,
        )

        def _on_runtime_ready(rt: dict[str, Any]) -> None:
            handle.cancel_cb = rt.get("cancel_cb")
            handle.team_manager = rt.get("team_manager")
            with handle.inbox_lock:
                handle.agent = rt.get("agent")
            creq = read_cancel_request(handle.cancel_path)
            if handle.cancel_event.is_set() or (creq is not None and creq.get("acknowledged_at") is None):
                reason = handle.cancel_reason or str((creq or {}).get("reason") or "user_requested")
                handle.trigger_live_cancel(reason=reason)

        plan.exec_cfg.event_bus = bus
        plan.exec_cfg.cancel_event = handle.cancel_event
        plan.exec_cfg.on_runtime_ready = _on_runtime_ready

        self.store.register(
            rec,
            state_path=plan.state_path,
            events_path=plan.events_path,
            goal_path=plan.goal_path,
            memory_path=plan.req.memory_path,
        )
        if not plan.is_resume:
            bus.emit("task.created", actor="user", payload={"kind": plan.req.kind, "title": plan.title, **plan.meta})
            if plan.req.task.strip():
                bus.emit("chat.user_message", actor="user", payload={"text": plan.req.task, "initial": True})
        if not queued:
            with self._lock:
                self._active[plan.task_id] = handle
        return plan.task_id, handle, plan.exec_cfg

    def _execute_handle(
        self,
        handle: _ActiveHandle,
        exec_cfg: RunSpec | CampaignConfig,
        *,
        allow_reopen: bool = False,
        queued: bool = False,
        start_reason: str = "execution started",
    ) -> dict[str, Any]:
        rec, prev = handle.lifecycle.transition(
            "running",
            reason=start_reason,
            summary_update={
                "executor_pid": os.getpid(),
                "cancel_requested": False,
                "cancel_acknowledged": False,
            },
            allow_reopen=allow_reopen,
            expected="pending" if queued else None,
        )
        self.store.sync_record(rec)
        handle.bus.emit(
            "task.status_changed",
            actor="system",
            payload={"from": prev, "to": "running", "reason": start_reason},
        )

        # Observe settlement.started & chat.assistant_message events
        emitted_assistant = [False]

        def _watch_runtime_events(ev) -> None:
            if ev.type == "chat.assistant_message":
                emitted_assistant[0] = True
            elif ev.type == "settlement.started":
                try:
                    r, p = handle.lifecycle.transition("settling", reason=str(ev.payload.get("reason") or "settlement"))
                    self.store.sync_record(r)
                    if p != "settling":
                        handle.bus.emit("task.status_changed", actor="system", payload={"from": p, "to": "settling"})
                except Exception:
                    pass

        sub_id = handle.bus.subscribe(_watch_runtime_events)
        done_watch = threading.Event()

        def _watch_control_plane() -> None:
            while not done_watch.wait(0.05):
                try:
                    handle.bus.sync_external()
                except Exception:
                    pass
                creq = read_cancel_request(handle.cancel_path)
                if creq is not None and creq.get("acknowledged_at") is None:
                    reason = str(creq.get("reason") or "user_requested")
                    handle.trigger_live_cancel(reason=reason)

        watcher = threading.Thread(target=_watch_control_plane, name=f"rill-ctrl-{handle.task_id}", daemon=True)
        watcher.start()

        try:
            try:
                if isinstance(exec_cfg, CampaignConfig):
                    res = self._campaign_executor(exec_cfg)
                else:
                    res = self._run_executor(exec_cfg)
            finally:
                # The handle remains active while terminal events and state are persisted.
                with handle.inbox_lock:
                    handle.agent = None
            handle.result = res

            raw_reply = str(res.get("reply") or "").strip()
            if raw_reply and not emitted_assistant[0]:
                # Strip optional `# status\n\n` heading written into result.md by headless runs
                clean_reply = raw_reply
                if clean_reply.startswith("# ") and "\n\n" in clean_reply:
                    first_line, rest = clean_reply.split("\n\n", 1)
                    if first_line[2:].strip().lower() in (
                        "done",
                        "replied",
                        "idle",
                        "stopped_max_turns",
                        "stopped_max_cost",
                        "stopped_max_wall",
                        "cancelled",
                        "error",
                    ):
                        clean_reply = rest.strip()
                if clean_reply:
                    handle.bus.emit(
                        "chat.assistant_message",
                        actor="assistant",
                        payload={"turn": res.get("turns"), "text": clean_reply},
                    )

            creq = read_cancel_request(handle.cancel_path)
            pending_cancel = creq is not None and creq.get("acknowledged_at") is None
            raw_status = str(res.get("status") or "")
            goal_status = str((res.get("goal_summary") or {}).get("status") or "")
            outcome_reason = str((res.get("outcome") or {}).get("stop_reason") or "")
            stop_reason = str(res.get("stop_reason") or outcome_reason or raw_status)
            was_cancelled = bool(handle.cancel_event.is_set() or pending_cancel or raw_status in ("cancelled", "stopped"))

            final_st, final_ev = classify_terminal_status(
                raw_status=raw_status,
                goal_status=goal_status,
                stop_reason=stop_reason,
                cancelled=was_cancelled,
            )

            if rec.interaction_mode == "chat" and final_st == "completed":
                final_st, final_ev = "idle", "task.status_changed"
            if rec.interaction_mode == "autonomous":
                acceptance = ((res.get("outcome") or {}).get("acceptance") or {}).get("status")
                if final_st == "completed" and acceptance != "passed":
                    final_st, final_ev = "waiting_approval", "task.status_changed"
                    stop_reason = "等待人工验收" if acceptance == "needs_human" else "交付检查未通过"
                if final_st == "stopped" and not was_cancelled and raw_status in _LIMIT_STOPPED_RAW_STATUSES:
                    final_st, final_ev = "paused", "task.status_changed"
            summary_patch: dict[str, Any] = {
                "raw_status": raw_status,
                "stop_reason": stop_reason,
                "cost_usd": res.get("cost_usd", res.get("total_cost_usd")),
                "cost_known": res.get("cost_known"),
                "elapsed_s": res.get("elapsed_s", res.get("total_elapsed_s")),
                "turns": res.get("turns"),
                "goal_summary": res.get("goal_summary"),
                "outcome": res.get("outcome"),
                "team_summary": res.get("team_summary"),
            }
            if was_cancelled:
                cancel_reason = handle.cancel_reason or str((creq or {}).get("reason") or stop_reason or "user_requested")
                ack = ack_cancel_request(
                    handle.cancel_path,
                    task_id=handle.task_id,
                    acknowledged_by=f"executor:{os.getpid()}",
                    reason=cancel_reason,
                )
                if rec.interaction_mode == "autonomous" and cancel_reason in _PAUSING_CANCEL_REASONS:
                    final_st, final_ev = "paused", "task.status_changed"
                stop_reason = cancel_reason
                summary_patch.update({
                    "cancel_requested": True,
                    "cancel_reason": cancel_reason,
                    "cancel_acknowledged": True,
                    "cancel_acknowledged_at": ack["acknowledged_at"],
                    "cancel_acknowledged_by": ack["acknowledged_by"],
                })

            rec, prev = handle.lifecycle.transition(
                final_st,
                reason=stop_reason or final_st,
                summary_update=summary_patch,
            )
            self.store.sync_record(rec)
            handle.bus.emit(
                "task.status_changed",
                actor="system",
                payload={"from": prev, "to": final_st, "reason": rec.status_reason},
            )
            if final_ev != "task.status_changed":
                ev_payload: dict[str, Any] = {
                    "status": final_st,
                    "raw_status": raw_status,
                    "reason": rec.status_reason,
                    "cost_usd": summary_patch["cost_usd"],
                }
                if was_cancelled:
                    ev_payload["acknowledged"] = True
                handle.bus.emit(final_ev, actor="system", payload=ev_payload)
            res["task_id"] = handle.task_id
            res["lifecycle_status"] = final_st
            return res
        except Exception as exc:
            handle.error = str(exc)
            creq = read_cancel_request(handle.cancel_path)
            pending_cancel = creq is not None and creq.get("acknowledged_at") is None
            if handle.cancel_event.is_set() or pending_cancel:
                cancel_reason = handle.cancel_reason or str((creq or {}).get("reason") or "user_requested")
                ack = ack_cancel_request(
                    handle.cancel_path,
                    task_id=handle.task_id,
                    acknowledged_by=f"executor:{os.getpid()}",
                    reason=cancel_reason,
                )
                paused = rec.interaction_mode == "autonomous" and cancel_reason in _PAUSING_CANCEL_REASONS
                rec, prev = handle.lifecycle.transition(
                    "paused" if paused else "stopped",
                    reason=cancel_reason,
                    summary_update={
                        "cancel_requested": True,
                        "cancel_reason": cancel_reason,
                        "cancel_acknowledged": True,
                        "cancel_acknowledged_at": ack["acknowledged_at"],
                        "cancel_acknowledged_by": ack["acknowledged_by"],
                    },
                )
                self.store.sync_record(rec)
                handle.bus.emit("task.status_changed", actor="system", payload={"from": prev, "to": rec.status, "reason": cancel_reason})
                if not paused:
                    handle.bus.emit("task.stopped", actor="system", payload={"reason": cancel_reason, "acknowledged": True})
            else:
                rec, prev = handle.lifecycle.transition("failed", reason=str(exc))
                self.store.sync_record(rec)
                handle.bus.emit("task.failed", actor="system", payload={"error": str(exc)})
                handle.bus.emit("task.status_changed", actor="system", payload={"from": prev, "to": "failed", "reason": str(exc)})
            raise
        finally:
            done_watch.set()
            watcher.join(timeout=1.0)
            handle.bus.unsubscribe(sub_id)
            with self._lock:
                self._active.pop(handle.task_id, None)

    def run_task(self, req: TaskRequest) -> dict[str, Any]:
        """Synchronously create and run a task (used by CLI `rill run` / `rill campaign`)."""
        plan = self._prepare_task_plan(req, prevalidate_provider=False)
        _tid, handle, exec_cfg = self._commit_task_context(plan)
        return self._execute_handle(handle, exec_cfg)

    def start_task(self, req: TaskRequest) -> dict[str, Any]:
        """Start a task asynchronously on a background worker thread (used by Workbench UI).

        Validates config, output-directory isolation, provider resolution, and zero-budget
        constraints BEFORE creating any disk state, registry entry, or active handle.
        """
        plan = self._prepare_task_plan(req, prevalidate_provider=True)
        task_id, handle, exec_cfg = self._commit_task_context(plan)

        def _bg() -> None:
            try:
                self._execute_handle(handle, exec_cfg)
            except Exception:
                pass

        th = threading.Thread(target=_bg, name=f"rill-{task_id}", daemon=True)
        handle.thread = th
        try:
            th.start()
        except Exception:
            with self._lock:
                self._active.pop(task_id, None)
            if not plan.is_resume:
                self.store.unregister(task_id)
            raise
        return {"task_id": task_id, "status": "running", "session_dir": str(handle.lifecycle.load().session_dir)}

    def is_active(self, task_id: str) -> bool:
        with self._lock:
            return task_id in self._active

    def wait_task(self, task_id: str, *, timeout_s: float = 10.0) -> TaskRecord | None:
        with self._lock:
            h = self._active.get(task_id)
        if h and h.thread is not None:
            h.thread.join(timeout=timeout_s)
            return self.store.get_record(task_id)
        deadline = time.monotonic() + timeout_s
        rec = self.store.get_record(task_id)
        while (rec and rec.interaction_mode == "autonomous"
               and rec.status in ("pending", "running", "settling") and time.monotonic() < deadline):
            time.sleep(0.05)
            rec = self.store.get_record(task_id)
        return rec

    def accept_delivery(self, task_id: str) -> dict[str, Any]:
        entry = self.store.get_entry(task_id)
        if not entry:
            raise KeyError(task_id)
        lifecycle = TaskLifecycleStore(Path(entry["state_path"]))
        rec = lifecycle.load()
        acceptance = ((rec.summary.get("outcome") or {}).get("acceptance") or {}).get("status")
        goal = rec.summary.get("goal_summary") or {}
        if (rec.interaction_mode != "autonomous" or rec.status != "waiting_approval"
                or acceptance != "needs_human" or rec.summary.get("raw_status") != "completed_by_model"
                or goal.get("status") in ("needs_clarification", "proposed_revision", "blocked")):
            raise InvalidTransitionError("该任务当前无需人工验收。")
        goal_path = self.store.resolve_goal_path(task_id)
        if goal_path is None or not goal.get("goal_id") or not goal.get("version"):
            raise InvalidTransitionError("缺少交付时的目标版本，请重新核对任务。")
        # Serialize acceptance against goal edits by the CLI or an external worker.
        with GoalStore(goal_path).locked_snapshot() as current:
            if (current["goal_id"] != goal["goal_id"] or current["version"] != goal["version"]
                    or current["status"] in ("blocked", "proposed_revision", "needs_clarification")
                    or (current.get("proposed_revision") or {}).get("status") == "pending_user_confirmation"):
                raise InvalidTransitionError("目标或审批状态已变更，请刷新后重新核对交付。")
            checks = [_criterion_definition(c).to_acceptance_check() for c in current.get("criteria", [])]
            result = evaluate_deliverables(Path(rec.workdir), checks)
            if result.status != "needs_human":
                failures = [c for c in result.checks if c["status"] in ("failed", "error")]
                reason = ", ".join(f"{c.get('path')}: {c['detail']}" for c in failures)
                raise InvalidTransitionError("交付复检未通过，请重新核对。" + reason)
            rec, prev = lifecycle.transition("completed", reason="accepted by user",
                                             expected="waiting_approval",
                                             summary_update={"accepted_by_user": True}, allow_noop=False)
        self.store.sync_record(rec)
        bus = self._get_event_bus(task_id)
        bus.emit("task.status_changed", actor="user", payload={"from": prev, "to": rec.status})
        bus.emit("task.completed", actor="user", payload={"accepted_by_user": True})
        return {"status": rec.status, "task_id": task_id}

    def send_message(self, task_id: str, message: str) -> dict[str, Any]:
        """Send an interactive user message to a task (live-queued if running, or starts a follow-up turn)."""
        text = str(message or "").strip()
        if not text:
            raise ValueError("消息内容不能为空。")

        with self._lock:
            active = self._active.get(task_id)
        if active is not None:
            with active.inbox_lock:
                rec = active.lifecycle.load()
                enqueue = getattr(active.agent, "queue_message", None)
                if rec.kind != "run":
                    raise InvalidTransitionError("Campaign 任务请使用 /steer 指令。")
                if rec.status != "running" or active.cancel_event.is_set() or not callable(enqueue):
                    raise InvalidTransitionError("当前任务暂时无法接收消息，请稍后重试。")
                enqueue(text)
                active.bus.emit("chat.user_message", actor="user", payload={"text": text, "queued_live": True})
            return {
                "ok": True,
                "task_id": task_id,
                "mode": "queued_live",
                "delivered_live": True,
                "status": rec.status,
            }

        entry = self.store.get_entry(task_id)
        if not entry or not entry.get("state_path"):
            raise KeyError(f"Unknown task_id: {task_id!r}")
        state_path = Path(entry["state_path"])
        lifecycle = TaskLifecycleStore(state_path)
        rec = lifecycle.load()
        if rec.status in ("running", "settling"):
            raise ValueError("任务正在其他进程中运行，暂不支持跨进程追加对话。")
        if rec.kind != "run":
            raise ValueError("多波次 Campaign 任务请使用 --resume 或 /steer 指令，不支持直接追加单轮对话。")

        sess_dir = Path(rec.session_dir).resolve()
        events_path = Path(entry["events_path"])
        cancel_path = cancel_request_path_for(state_path)
        settings = rec.summary.get("chat_settings") or {}
        req = TaskRequest(
            task=rec.objective,
            workdir=Path(rec.workdir),
            kind="run",
            interaction_mode=rec.interaction_mode,
            **{key: settings[key] for key in (
                "effort", "max_turns", "max_wall_s", "enable_goal_tool", "enable_team_tool",
                "settlement_enabled", "settlement_max_turns", "enable_subagent", "max_subagents",
            ) if key in settings},
            title=rec.title,
            session_dir=sess_dir,
            profile=rec.profile,
            mode=rec.mode,
            provider=rec.provider_alias or None,
            model=rec.model_id or None,
            sandbox=rec.sandbox,
            airgap=rec.airgap,
            max_total_cost=rec.max_cost_usd,
            memory_path=Path(entry["memory_path"]) if entry.get("memory_path") else None,
        )
        exec_cfg, _meta = self.build_run_spec(req, task_id=task_id, session_dir=sess_dir)
        exec_cfg.followup_message = text
        # Pre-validate provider & zero-budget constraints before mutating state or spawning thread
        self._validate_provider_config(exec_cfg)

        bus = self._get_event_bus(task_id, events_path)
        clear_cancel_request(cancel_path)
        handle = _ActiveHandle(
            task_id=task_id,
            lifecycle=lifecycle,
            bus=bus,
            cancel_path=cancel_path,
        )

        def _on_runtime_ready(rt: dict[str, Any]) -> None:
            handle.cancel_cb = rt.get("cancel_cb")
            handle.team_manager = rt.get("team_manager")
            with handle.inbox_lock:
                handle.agent = rt.get("agent")
            creq = read_cancel_request(handle.cancel_path)
            if handle.cancel_event.is_set() or (creq is not None and creq.get("acknowledged_at") is None):
                reason = handle.cancel_reason or str((creq or {}).get("reason") or "user_requested")
                handle.trigger_live_cancel(reason=reason)

        exec_cfg.event_bus = bus
        exec_cfg.cancel_event = handle.cancel_event
        exec_cfg.on_runtime_ready = _on_runtime_ready

        with self._lock:
            if task_id in self._active:
                raise ValueError("任务已在运行中，请稍后重试。")
            self._active[task_id] = handle

        bus.emit("chat.user_message", actor="user", payload={"text": text, "followup": True})

        def _bg() -> None:
            try:
                self._execute_handle(handle, exec_cfg, allow_reopen=True, start_reason="user follow-up message")
            except Exception:
                pass

        th = threading.Thread(target=_bg, name=f"rill-chat-{task_id}", daemon=True)
        handle.thread = th
        try:
            th.start()
        except Exception:
            with self._lock:
                self._active.pop(task_id, None)
            raise
        return {
            "ok": True,
            "task_id": task_id,
            "mode": "followup_started",
            "delivered_live": True,
            "status": "running",
        }

    def pause_task(self, task_id: str) -> dict[str, Any]:
        rec = self.store.get_record(task_id)
        if not rec:
            raise KeyError(task_id)
        if rec.interaction_mode != "autonomous" or rec.status not in ("running", "settling"):
            raise InvalidTransitionError("仅运行中的自动化任务可以暂停。")
        return self.stop_task(task_id, reason="user_pause")

    def stop_task(self, task_id: str, *, reason: str = "user_requested") -> dict[str, Any]:
        with self._lock:
            h = self._active.get(task_id)
        if h is not None:
            creq = write_cancel_request(h.cancel_path, task_id=task_id, reason=reason, requested_by="user")
            h.trigger_live_cancel(reason=reason)
            updated = h.lifecycle.update_summary({
                "cancel_requested": True,
                "cancel_reason": reason,
                "cancel_requested_at": creq["requested_at"],
                "cancel_acknowledged": False,
            })
            self.store.sync_record(updated)
            h.bus.emit("task.stop_requested", actor="user", payload={"reason": reason, "live_signaled": True})
            return {
                "ok": True,
                "task_id": task_id,
                "status": updated.status,
                "stop_requested": True,
                "live_cancelled": True,
                "acknowledged": updated.status == "stopped",
                "cancel_request_path": str(h.cancel_path),
            }

        entry = self.store.get_entry(task_id)
        if not entry or not entry.get("state_path"):
            raise KeyError(f"Unknown task_id: {task_id!r}")
        state_path = Path(entry["state_path"])
        lc = TaskLifecycleStore(state_path)
        cur_rec = lc.load()
        bus = self._get_event_bus(task_id, Path(entry["events_path"]))
        cancel_path = cancel_request_path_for(state_path)

        if cur_rec.status == "stopped":
            return {
                "ok": True,
                "task_id": task_id,
                "status": "stopped",
                "stop_requested": False,
                "live_cancelled": False,
                "acknowledged": True,
                "cancel_request_path": str(cancel_path),
            }
        if cur_rec.status == "completed":
            raise InvalidTransitionError(f"Task {task_id!r} is already completed and cannot be stopped")

        creq = write_cancel_request(cancel_path, task_id=task_id, reason=reason, requested_by="user")
        if cur_rec.status in ("running", "settling"):
            # Active in another process: persist cancel request and wait for owning executor to acknowledge
            updated = lc.update_summary({
                "cancel_requested": True,
                "cancel_reason": reason,
                "cancel_requested_at": creq["requested_at"],
                "cancel_acknowledged": False,
            })
            self.store.sync_record(updated)
            bus.emit(
                "task.stop_requested",
                actor="user",
                payload={"reason": reason, "live_signaled": False, "cross_process": True},
            )
            return {
                "ok": True,
                "task_id": task_id,
                "status": updated.status,
                "stop_requested": True,
                "live_cancelled": False,
                "acknowledged": False,
                "cancel_request_path": str(cancel_path),
            }

        # Non-executing state (pending / paused / waiting_approval / blocked / failed): stop immediately
        ack = ack_cancel_request(
            cancel_path,
            task_id=task_id,
            acknowledged_by="service_offline",
            reason=reason,
        )
        rec, prev = lc.transition(
            "stopped",
            reason=reason,
            summary_update={
                "cancel_requested": True,
                "cancel_reason": reason,
                "cancel_requested_at": creq["requested_at"],
                "cancel_acknowledged": True,
                "cancel_acknowledged_at": ack["acknowledged_at"],
                "cancel_acknowledged_by": ack["acknowledged_by"],
            },
        )
        self.store.sync_record(rec)
        bus.emit("task.stop_requested", actor="user", payload={"reason": reason, "live_signaled": False})
        bus.emit("task.status_changed", actor="user", payload={"from": prev, "to": "stopped", "reason": reason})
        bus.emit("task.stopped", actor="user", payload={"reason": reason, "acknowledged": True})
        return {
            "ok": True,
            "task_id": task_id,
            "status": rec.status,
            "stop_requested": True,
            "live_cancelled": False,
            "acknowledged": True,
            "cancel_request_path": str(cancel_path),
        }

    def _sync_after_goal_mutation(
        self,
        task_id: str,
        goal_store: GoalStore,
        *,
        action_reason: str,
        bus: EventBus | None,
        unblock_if_active: bool = False,
    ) -> TaskRecord | None:
        entry = self.store.get_entry(task_id)
        if not entry or not entry.get("state_path"):
            return None
        with self._lock:
            h = self._active.get(task_id)
        lc = h.lifecycle if h is not None else TaskLifecycleStore(Path(entry["state_path"]))
        gdata = goal_store.load()
        gsummary = goal_store.summary()
        new_objective = str(gdata.get("objective") or "")

        cur = lc.load()
        target_status: str | None = None
        if cur.status == "waiting_approval" and gdata.get("status") == "active":
            target_status = "running" if h is not None else "paused"
        elif unblock_if_active and cur.status == "blocked" and gdata.get("status") == "active":
            target_status = "running" if h is not None else "paused"

        if target_status is not None and target_status != cur.status:
            rec, prev = lc.transition(
                target_status,
                reason=action_reason,
                summary_update={"goal_summary": gsummary},
            )
            if new_objective and rec.objective != new_objective:
                rec = lc.update_fields(objective=new_objective)
            self.store.sync_record(rec)
            if bus is not None:
                bus.emit(
                    "task.status_changed",
                    actor="user",
                    payload={"from": prev, "to": target_status, "reason": action_reason},
                )
            return rec

        rec = lc.update_fields(
            objective=(new_objective if new_objective else None),
            summary_update={"goal_summary": gsummary},
        )
        self.store.sync_record(rec)
        return rec

    def approve_goal_proposal(self, task_id: str, *, proposal_id: str, approve: bool, note: str = "") -> dict[str, Any]:
        gpath = self.store.resolve_goal_path(task_id)
        if gpath is None:
            raise FileNotFoundError(f"No goal.json found for task {task_id!r}")
        store = GoalStore(gpath)
        updated = store.confirm_proposed_revision(proposal_id=proposal_id, approve=approve, note=note)
        entry = self.store.get_entry(task_id)
        bus = self._get_event_bus(task_id, Path(entry["events_path"])) if (entry and entry.get("events_path")) else None
        if bus is not None:
            bus.emit(
                "goal.proposal_decided",
                actor="user",
                payload={"proposal_id": proposal_id, "approved": approve, "version": updated.get("version"), "note": note},
            )
            if approve:
                bus.emit(
                    "goal.revised",
                    actor="user",
                    payload={"version": updated.get("version"), "objective": updated.get("objective")},
                )
        action_reason = note or ("goal proposal approved" if approve else "goal proposal rejected")
        rec = self._sync_after_goal_mutation(
            task_id, store, action_reason=action_reason, bus=bus, unblock_if_active=approve,
        )
        return {
            "ok": True,
            "task_id": task_id,
            "approved": approve,
            "goal": updated,
            "goal_summary": store.summary(),
            "task_status": rec.status if rec is not None else None,
            "objective": rec.objective if rec is not None else updated.get("objective"),
        }

    def revise_goal(
        self,
        task_id: str,
        *,
        objective: str | None = None,
        scope: list[str] | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        gpath = self.store.resolve_goal_path(task_id)
        if gpath is None:
            raise FileNotFoundError(f"No goal.json found for task {task_id!r}")
        store = GoalStore(gpath)
        updated = store.apply_user_revision(objective=objective, scope=scope, note=note)
        entry = self.store.get_entry(task_id)
        bus = self._get_event_bus(task_id, Path(entry["events_path"])) if (entry and entry.get("events_path")) else None
        if bus is not None:
            bus.emit(
                "goal.revised",
                actor="user",
                payload={"version": updated.get("version"), "objective": updated.get("objective"), "note": note},
            )
        action_reason = note or "goal revised by user"
        rec = self._sync_after_goal_mutation(
            task_id,
            store,
            action_reason=action_reason,
            bus=bus,
            unblock_if_active=True,
        )
        return {
            "ok": True,
            "task_id": task_id,
            "goal": updated,
            "goal_summary": store.summary(),
            "task_status": rec.status if rec is not None else None,
            "objective": rec.objective if rec is not None else updated.get("objective"),
        }

    def steer_team_member(self, task_id: str, member_name: str, message: str) -> dict[str, Any]:
        with self._lock:
            h = self._active.get(task_id)
        if h is not None and h.team_manager is not None:
            res = h.team_manager.send_message(member_name, message, steer=True)
            h.bus.emit(
                "team.steered",
                actor="user",
                payload={"member": member_name, "message": message, "delivered_live": res.get("delivered_live", False)},
            )
            return res

        # Persisted fallback: append steer entry to member mailbox if present
        entry = self.store.get_entry(task_id)
        if not entry:
            raise KeyError(f"Unknown task_id: {task_id!r}")
        sess = Path(entry["session_dir"])
        mb_file = sess / "rill_meta" / "team" / member_name / "mailbox.jsonl"
        mb_file.parent.mkdir(parents=True, exist_ok=True)
        with mb_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": round(time.time(), 3), "kind": "steer", "text": message}, ensure_ascii=False) + "\n")
        if entry.get("events_path"):
            self._get_event_bus(task_id, Path(entry["events_path"])).emit(
                "team.steered",
                actor="user",
                payload={"member": member_name, "message": message, "delivered_live": False},
            )
        return {"ok": True, "name": member_name, "delivered_live": False}

    def subscribe(self, task_id: str, callback: EventSubscriber) -> int | None:
        try:
            bus = self._get_event_bus(task_id)
        except KeyError:
            return None
        return bus.subscribe(callback)

    def unsubscribe(self, task_id: str, sub_id: int) -> None:
        try:
            bus = self._get_event_bus(task_id)
        except KeyError:
            return
        bus.unsubscribe(sub_id)

    def get_snapshot(self, task_id: str) -> dict[str, Any]:
        rec = self.store.get_record(task_id)
        if rec is None:
            raise KeyError(f"Unknown task_id: {task_id!r}")
        gpath = self.store.resolve_goal_path(task_id)
        goal_summary = GoalStore(gpath).summary() if (gpath and gpath.is_file()) else None
        events = self.store.get_events(task_id)
        from rill.service.recovery import classify_task_outcome, load_retry_state

        state_path = Path(self.store.get_entry(task_id)["state_path"])
        recovery_view = classify_task_outcome(rec, load_retry_state(state_path))
        summary = rec.summary or {}
        elapsed_s = summary.get("elapsed_s")
        if elapsed_s is None and rec.started_at:
            import time as _time

            elapsed_s = max(0.0, round((rec.ended_at or _time.time()) - rec.started_at, 3))
        return {
            "task": rec.to_dict(),
            "goal_summary": goal_summary,
            "events_count": len(events),
            "last_seq": events[-1].seq if events else 0,
            "dual_graph_summary": self.store.build_dual_graph(task_id)["summary"],
            "recovery": recovery_view,
            "checkpoint": recovery_view.get("checkpoint"),
            # Task-detail view fields (all derived from persisted state; no mock data).
            "stage": _stage_label(rec, recovery_view),
            "elapsed_s": elapsed_s,
            "used_budget_usd": summary.get("cost_usd"),
            "cost_known": summary.get("cost_known", True),
            "max_cost_usd": rec.max_cost_usd,
            "attempts": recovery_view.get("attempts", 0),
            "next_retry_at": recovery_view.get("next_retry_at"),
        }
