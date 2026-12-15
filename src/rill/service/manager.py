"""Shared Application Service (`RillService`) for CLI and Workbench UI.

Coordinates unified configuration, provider/budget pre-validation, formal task lifecycle
transitions, structured `events.jsonl` emission, live cancellation, goal approval/revisions,
and live `team.steer` control — without introducing any web/UI dependency.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from rill.campaign import CampaignConfig, run_campaign
from rill.config.settings import resolve_config
from rill.core.events import EventBus, EventSubscriber
from rill.core.goal import GoalStore
from rill.core.lifecycle import TaskLifecycleStore, TaskRecord, new_task_id
from rill.profiles import resolve_profile
from rill.runner import FeatureConfig, RunSpec, _resolve_provider_bundle, run_agent
from rill.service.store import TaskRegistryStore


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
    max_wall_s: int | None = None
    max_total_cost: float | None = None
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
    max_waves: int = 24
    stall_timeout_s: int = 600
    stuck_hard_stop: int = 4
    resume: bool = False


class _ActiveHandle:
    def __init__(self, *, task_id: str, lifecycle: TaskLifecycleStore, bus: EventBus) -> None:
        self.task_id = task_id
        self.lifecycle = lifecycle
        self.bus = bus
        self.cancel_event = threading.Event()
        self.cancel_cb: Callable[[], None] | None = None
        self.team_manager: Any = None
        self.thread: threading.Thread | None = None
        self.result: dict[str, Any] | None = None
        self.error: str | None = None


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

    def _resolve_budget_cap(self, explicit: float | None, cfg_bundle: dict[str, Any], *, fallback: float, is_campaign: bool) -> float:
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
            workdir=workdir,
            session_dir=session_dir,
            mode=mode,
            provider_preset=provider_preset,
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
    ) -> tuple[CampaignConfig, dict[str, Any]]:
        workdir = Path(req.workdir).resolve()
        cfg_bundle = resolve_config(workspace=workdir, home=self.store.home)
        cfg = cfg_bundle["values"]
        profile_name = req.profile or str(cfg.get("profile") or "security")
        mode = req.mode or str(cfg.get("mode") or "audit")
        default_model = str(cfg.get("default_model") or "deepseek")
        provider_preset = req.provider or (None if req.model else default_model)
        sandbox = req.sandbox or "docker"
        docker_image = req.docker_image or str(cfg.get("docker_image") or "rill-sandbox:latest")
        airgap = bool(req.airgap if req.airgap is not None else (bool(req.egress_allow) or cfg.get("airgap", False)))
        max_cost = self._resolve_budget_cap(req.max_total_cost, cfg_bundle, fallback=2.50, is_campaign=True)

        ccfg = CampaignConfig(
            task=req.task,
            workdir=workdir,
            campaign_dir=campaign_dir,
            mode=mode,
            provider_preset=provider_preset,
            model=req.model,
            reasoning_effort=req.effort or str(cfg.get("effort") or "medium"),
            sandbox=sandbox,
            docker_image=docker_image,
            docker_egress_allowlist=(list(req.egress_allow or []) if airgap else None),
            extra_mounts=list(req.extra_mounts or []),
            max_total_wall_s=req.max_wall_s or 18000,
            max_total_cost_usd=max_cost,
            wave_max_wall_s=req.wave_max_wall_s,
            wave_max_turns=req.wave_max_turns,
            max_waves=req.max_waves,
            stall_timeout_s=req.stall_timeout_s,
            max_subagents_total=req.max_subagents,
            stuck_hard_stop_nudges=req.stuck_hard_stop,
            resume=req.resume,
            enable_goal_tool=bool(req.enable_goal_tool if req.enable_goal_tool is not None else True),
            enable_team_tool=bool(req.enable_team_tool if req.enable_team_tool is not None else False),
            settlement_enabled=bool(req.settlement_enabled if req.settlement_enabled is not None else True),
            settlement_max_turns=req.settlement_max_turns,
            profile=profile_name,
            memory_path=req.memory_path,
            task_id=task_id,
            event_bus=event_bus,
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

    def _create_task_context(self, req: TaskRequest) -> tuple[str, _ActiveHandle, RunSpec | CampaignConfig]:
        task_id = new_task_id("camp" if req.kind == "campaign" else "run")
        if req.kind == "campaign":
            sess_dir = Path(req.out_dir).resolve() if req.out_dir else (self.store.tasks_root / task_id)
        else:
            sess_dir = Path(req.session_dir).resolve() if req.session_dir else (self.store.tasks_root / task_id)
        sess_dir.mkdir(parents=True, exist_ok=True)
        meta_dir = sess_dir / ("campaign_meta" if req.kind == "campaign" else "rill_meta")
        meta_dir.mkdir(parents=True, exist_ok=True)

        state_path = meta_dir / "task_state.json"
        events_path = meta_dir / "events.jsonl"
        bus = EventBus(events_path, task_id=task_id)

        handle_box: list[_ActiveHandle] = []

        def _on_runtime_ready(rt: dict[str, Any]) -> None:
            if not handle_box:
                return
            h = handle_box[0]
            h.cancel_cb = rt.get("cancel_cb")
            h.team_manager = rt.get("team_manager")

        if req.kind == "campaign":
            exec_cfg, meta = self.build_campaign_config(req, task_id=task_id, campaign_dir=sess_dir, event_bus=bus)
            goal_path = meta_dir / "goal.json"
        else:
            exec_cfg, meta = self.build_run_spec(
                req,
                task_id=task_id,
                session_dir=sess_dir,
                event_bus=bus,
                cancel_event=None,
                on_runtime_ready=_on_runtime_ready,
            )
            goal_path = meta_dir / "goal.json"

        title = req.title.strip() or f"{Path(req.workdir).resolve().name} ({meta['mode']})"
        rec = TaskRecord(
            task_id=task_id,
            kind=req.kind,
            title=title,
            objective=req.task,
            workdir=str(Path(req.workdir).resolve()),
            session_dir=str(sess_dir),
            profile=meta["profile"],
            mode=meta["mode"],
            provider_alias=meta["provider_alias"],
            model_id=meta["model_id"],
            sandbox=meta["sandbox"],
            airgap=meta["airgap"],
            max_cost_usd=meta["max_cost_usd"],
            status="pending",
        )
        lifecycle = TaskLifecycleStore(state_path, initial=rec)
        handle = _ActiveHandle(task_id=task_id, lifecycle=lifecycle, bus=bus)
        handle_box.append(handle)
        if isinstance(exec_cfg, RunSpec):
            exec_cfg.cancel_event = handle.cancel_event

        self.store.register(
            rec,
            state_path=state_path,
            events_path=events_path,
            goal_path=goal_path,
            memory_path=req.memory_path,
        )
        bus.emit("task.created", actor="user", payload={"kind": req.kind, "title": title, **meta})
        with self._lock:
            self._active[task_id] = handle
        return task_id, handle, exec_cfg

    def _execute_handle(self, handle: _ActiveHandle, exec_cfg: RunSpec | CampaignConfig) -> dict[str, Any]:
        rec, prev = handle.lifecycle.transition("running", reason="execution started")
        self.store.sync_record(rec)
        handle.bus.emit("task.status_changed", actor="system", payload={"from": prev, "to": "running", "reason": "execution started"})

        # Observe settlement.started events to keep lifecycle status in sync
        def _watch_settlement(ev) -> None:
            if ev.type == "settlement.started":
                try:
                    r, p = handle.lifecycle.transition("settling", reason=str(ev.payload.get("reason") or "settlement"))
                    self.store.sync_record(r)
                    if p != "settling":
                        handle.bus.emit("task.status_changed", actor="system", payload={"from": p, "to": "settling"})
                except Exception:
                    pass

        sub_id = handle.bus.subscribe(_watch_settlement)
        try:
            if isinstance(exec_cfg, CampaignConfig):
                res = self._campaign_executor(exec_cfg)
            else:
                res = self._run_executor(exec_cfg)
            handle.result = res

            goal_status = str((res.get("goal_summary") or {}).get("status") or "")
            raw_status = str(res.get("status") or "done")
            if handle.cancel_event.is_set() or raw_status in ("cancelled", "stopped"):
                final_st, final_ev = "stopped", "task.stopped"
            elif goal_status == "blocked":
                final_st, final_ev = "blocked", "task.status_changed"
            elif goal_status in ("proposed_revision", "needs_clarification"):
                final_st, final_ev = "waiting_approval", "task.status_changed"
            elif raw_status in ("error", "timeout", "failed"):
                final_st, final_ev = "failed", "task.failed"
            else:
                final_st, final_ev = "completed", "task.completed"

            summary_patch = {
                "raw_status": raw_status,
                "cost_usd": res.get("cost_usd", res.get("total_cost_usd")),
                "cost_known": res.get("cost_known"),
                "elapsed_s": res.get("elapsed_s", res.get("total_elapsed_s")),
                "turns": res.get("turns"),
                "goal_summary": res.get("goal_summary"),
                "outcome": res.get("outcome"),
                "team_summary": res.get("team_summary"),
            }
            rec, prev = handle.lifecycle.transition(final_st, reason=str(res.get("stop_reason") or raw_status), summary_update=summary_patch)
            self.store.sync_record(rec)
            handle.bus.emit("task.status_changed", actor="system", payload={"from": prev, "to": final_st, "reason": rec.status_reason})
            if final_ev != "task.status_changed":
                handle.bus.emit(final_ev, actor="system", payload={"status": final_st, "cost_usd": summary_patch["cost_usd"]})
            res["task_id"] = handle.task_id
            res["lifecycle_status"] = final_st
            return res
        except Exception as exc:
            handle.error = str(exc)
            rec, prev = handle.lifecycle.transition("failed", reason=str(exc))
            self.store.sync_record(rec)
            handle.bus.emit("task.failed", actor="system", payload={"error": str(exc)})
            handle.bus.emit("task.status_changed", actor="system", payload={"from": prev, "to": "failed", "reason": str(exc)})
            raise
        finally:
            handle.bus.unsubscribe(sub_id)
            with self._lock:
                self._active.pop(handle.task_id, None)

    def run_task(self, req: TaskRequest) -> dict[str, Any]:
        """Synchronously create and run a task (used by CLI `rill run` / `rill campaign`)."""
        _tid, handle, exec_cfg = self._create_task_context(req)
        return self._execute_handle(handle, exec_cfg)

    def start_task(self, req: TaskRequest) -> dict[str, Any]:
        """Start a task asynchronously on a background worker thread (used by Workbench UI)."""
        task_id, handle, exec_cfg = self._create_task_context(req)
        # Validate provider & zero-budget synchronously for async callers before spawning thread
        if isinstance(exec_cfg, RunSpec):
            _resolve_provider_bundle(exec_cfg)
        else:
            probe_feat, _ = resolve_profile(exec_cfg.profile, mode=exec_cfg.mode, max_total_cost_usd=exec_cfg.max_total_cost_usd)
            _resolve_provider_bundle(RunSpec(
                task=exec_cfg.task,
                workdir=exec_cfg.workdir,
                mode=exec_cfg.mode,
                provider_preset=exec_cfg.provider_preset,
                model=exec_cfg.model,
                max_cost_usd=exec_cfg.max_total_cost_usd,
                features=probe_feat,
                profile=exec_cfg.profile,
            ))

        def _bg() -> None:
            try:
                self._execute_handle(handle, exec_cfg)
            except Exception:
                pass

        th = threading.Thread(target=_bg, name=f"rill-{task_id}", daemon=True)
        handle.thread = th
        th.start()
        return {"task_id": task_id, "status": "running", "session_dir": str(handle.lifecycle.load().session_dir)}

    def wait_task(self, task_id: str, *, timeout_s: float = 10.0) -> TaskRecord | None:
        with self._lock:
            h = self._active.get(task_id)
        if h and h.thread is not None:
            h.thread.join(timeout=timeout_s)
        return self.store.get_record(task_id)

    def stop_task(self, task_id: str, *, reason: str = "user_requested") -> dict[str, Any]:
        with self._lock:
            h = self._active.get(task_id)
        if h is not None:
            h.cancel_event.set()
            if h.cancel_cb is not None:
                try:
                    h.cancel_cb()
                except Exception:
                    pass
            if h.team_manager is not None:
                try:
                    h.team_manager.shutdown_all()
                except Exception:
                    pass
            rec, prev = h.lifecycle.transition("stopped", reason=reason)
            self.store.sync_record(rec)
            h.bus.emit("task.stopped", actor="user", payload={"reason": reason})
            if prev != "stopped":
                h.bus.emit("task.status_changed", actor="user", payload={"from": prev, "to": "stopped", "reason": reason})
            return {"ok": True, "task_id": task_id, "status": rec.status, "live_cancelled": True}

        entry = self.store.get_entry(task_id)
        if not entry or not entry.get("state_path"):
            raise KeyError(f"Unknown task_id: {task_id!r}")
        lc = TaskLifecycleStore(Path(entry["state_path"]))
        bus = EventBus(Path(entry["events_path"]), task_id=task_id)
        rec, prev = lc.transition("stopped", reason=reason)
        self.store.sync_record(rec)
        bus.emit("task.stopped", actor="user", payload={"reason": reason})
        if prev != "stopped":
            bus.emit("task.status_changed", actor="user", payload={"from": prev, "to": "stopped", "reason": reason})
        return {"ok": True, "task_id": task_id, "status": rec.status, "live_cancelled": False}

    def approve_goal_proposal(self, task_id: str, *, approve: bool, note: str = "") -> dict[str, Any]:
        gpath = self.store.resolve_goal_path(task_id)
        if gpath is None:
            raise FileNotFoundError(f"No goal.json found for task {task_id!r}")
        store = GoalStore(gpath)
        updated = store.confirm_proposed_revision(approve=approve, note=note)
        entry = self.store.get_entry(task_id)
        if entry and entry.get("events_path"):
            bus = EventBus(Path(entry["events_path"]), task_id=task_id)
            bus.emit(
                "goal.proposal_decided",
                actor="user",
                payload={"approved": approve, "version": updated.get("version"), "note": note},
            )
            if approve:
                bus.emit("goal.revised", actor="user", payload={"version": updated.get("version"), "objective": updated.get("objective")})
        return {"ok": True, "task_id": task_id, "approved": approve, "goal": updated}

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
        if entry and entry.get("events_path"):
            EventBus(Path(entry["events_path"]), task_id=task_id).emit(
                "goal.revised",
                actor="user",
                payload={"version": updated.get("version"), "objective": updated.get("objective"), "note": note},
            )
        return {"ok": True, "task_id": task_id, "goal": updated}

    def steer_team_member(self, task_id: str, member_name: str, message: str) -> dict[str, Any]:
        with self._lock:
            h = self._active.get(task_id)
        if h is not None and h.team_manager is not None:
            res = h.team_manager.send_message(member_name, message, steer=True)
            h.bus.emit("team.steered", actor="user", payload={"member": member_name, "message": message, "delivered_live": res.get("delivered_live", False)})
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
            EventBus(Path(entry["events_path"]), task_id=task_id).emit(
                "team.steered", actor="user", payload={"member": member_name, "message": message, "delivered_live": False}
            )
        return {"ok": True, "name": member_name, "delivered_live": False}

    def subscribe(self, task_id: str, callback: EventSubscriber) -> int | None:
        with self._lock:
            h = self._active.get(task_id)
        if h is None:
            return None
        return h.bus.subscribe(callback)

    def unsubscribe(self, task_id: str, sub_id: int) -> None:
        with self._lock:
            h = self._active.get(task_id)
        if h is not None:
            h.bus.unsubscribe(sub_id)

    def get_snapshot(self, task_id: str) -> dict[str, Any]:
        rec = self.store.get_record(task_id)
        if rec is None:
            raise KeyError(f"Unknown task_id: {task_id!r}")
        gpath = self.store.resolve_goal_path(task_id)
        goal_summary = GoalStore(gpath).summary() if (gpath and gpath.is_file()) else None
        events = self.store.get_events(task_id)
        return {
            "task": rec.to_dict(),
            "goal_summary": goal_summary,
            "events_count": len(events),
            "last_seq": events[-1].seq if events else 0,
            "dual_graph_summary": self.store.build_dual_graph(task_id)["summary"],
        }
