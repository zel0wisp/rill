"""FastAPI HTTP/SSE Workbench backend built directly on top of `RillService`.

All business logic lives in `rill.service`, `rill.core`, and `rill.config`; this module
only handles HTTP validation, local auth/CORS security, SSE streaming, safe read-only
file previews, and optional static SPA asset serving for PR #4.
"""
from __future__ import annotations

import codecs
import hmac
import json
import math
import os
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from rill._version import __version__
from rill.config.models import BUILTIN_MODELS, ModelRegistry
from rill.config.model_probe import check_provider, normalize_base
from rill.config.settings import (
    CONFIG_DEFAULTS,
    TRUST_SCOPES,
    TrustStore,
    resolve_config,
    save_user_config_value,
)
from rill.core.goal import GoalStore
from rill.core.lifecycle import InvalidTransitionError
from rill.doctor import run_doctor
from rill.extensions.plugins import ExtensionConflictError, PluginRegistry
from rill.extensions.skills import SkillRegistry
from rill.service.manager import RillService, TaskRequest
from rill.service.worker import AutomationQueue
from rill.workbench import DEFAULT_CORS_ORIGINS
from rill.workbench.schemas import (
    AddModelPayload,
    AutostartActionPayload,
    BudgetUpdatePayload,
    ModelTestPayload,
    ProviderCheckPayload,
    UpdateModelPayload,
    CreateTaskPayload,
    GoalDecisionPayload,
    GoalRevisePayload,
    SchedulePayload,
    InstallExtensionPayload,
    SendMessagePayload,
    StopTaskPayload,
    WorkerConfigPayload,
    WorkerStopPayload,
    TeamSteerPayload,
    ToggleExtensionPayload,
    TrustWorkspacePayload,
    UpdateConfigPayload,
)
from rill.workbench.sse import parse_last_event_id, stream_task_events

_MAX_PREVIEW_BYTES = 256 * 1024


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _resolve_confined_file(root_dir: Path, rel_path: str) -> Path:
    """Resolve `rel_path` strictly inside `root_dir`, rejecting traversal and symlinks outside root."""
    if not rel_path or rel_path.strip() == "":
        raise HTTPException(status_code=400, detail="File path must not be empty.")
    root_resolved = root_dir.resolve()
    cand = (root_resolved / rel_path).resolve()
    try:
        cand.relative_to(root_resolved)
    except ValueError:
        raise HTTPException(status_code=403, detail="Access denied: path escapes allowed root directory.")
    if not cand.is_file():
        raise HTTPException(status_code=404, detail=f"File not found: {rel_path}")
    return cand


def _coerce_config_value(key: str, raw: Any) -> Any:
    default = CONFIG_DEFAULTS[key]
    if isinstance(default, bool):
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            token = raw.strip().lower()
            if token in ("1", "true", "yes", "on"):
                return True
            if token in ("0", "false", "no", "off"):
                return False
        raise ValueError(f"Expected boolean for {key!r}")
    if isinstance(default, int):
        if isinstance(raw, bool) or not isinstance(raw, (int, str)):
            raise ValueError(f"Expected integer for {key!r}")
        return int(raw)
    if isinstance(default, float):
        if isinstance(raw, bool) or not math.isfinite(value := float(raw)):
            raise ValueError(f"Expected finite number for {key!r}")
        return value
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"Expected non-empty string for {key!r}")
    choices = {
        "profile": ("neutral", "objective", "security"),
        "mode": ("ctf", "audit"),
        "sandbox": ("local", "docker"),
        "effort": ("low", "medium", "high"),
    }
    if key in choices and raw.strip() not in choices[key]:
        raise ValueError(f"Expected one of {choices[key]} for {key!r}")
    return raw.strip()


def create_workbench_app(
    *,
    service: RillService | None = None,
    home: Path | None = None,
    auth_token: str | None = None,
    static_dir: Path | None = None,
    cors_origins: list[str] | tuple[str, ...] | None = None,
    sse_heartbeat_s: float = 15.0,
    sse_poll_s: float = 0.15,
) -> FastAPI:
    """Construct the FastAPI ASGI application for the local Rill Workbench."""
    svc = service or RillService(home=home)
    queue = AutomationQueue(svc)
    rill_home = svc.store.home
    from rill.service.scheduler import ScheduleStore, Scheduler

    sched_store = ScheduleStore(rill_home)
    scheduler = Scheduler(rill_home, service=svc, queue=queue, store=sched_store)
    expected_token = (auth_token or "").strip() or None
    origins = list(cors_origins) if cors_origins is not None else list(DEFAULT_CORS_ORIGINS)

    default_static = Path(__file__).resolve().parent / "static"
    resolved_static = Path(static_dir).resolve() if static_dir is not None else default_static
    has_static_ui = (resolved_static / "index.html").is_file()

    app = FastAPI(
        title="Rill Workbench API",
        version=__version__,
        description="Local HTTP/SSE application facade for Rill tasks, Dual-Graph inspection, Goal governance, and Team control.",
    )
    app.state.rill_service = svc

    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Last-Event-ID"],
    )

    def _require_auth(
        authorization: str | None = Header(default=None),
        token: str | None = Query(default=None),
    ) -> None:
        if expected_token is None:
            return
        supplied: str | None = None
        if authorization and authorization.lower().startswith("bearer "):
            supplied = authorization[7:].strip()
        elif token:
            supplied = token.strip()
        if not supplied or not hmac.compare_digest(supplied, expected_token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized: provide valid Bearer token or ?token= parameter.",
            )

    auth_dep = [Depends(_require_auth)]

    # ------------------------------------------------------------------
    # System / Health / Doctor / Config / Trust
    # ------------------------------------------------------------------

    @app.get("/api/v1/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "service": "rill-workbench",
            "version": __version__,
            "auth_required": expected_token is not None,
            "static_ui_ready": has_static_ui,
        }

    @app.get("/api/v1/doctor", dependencies=auth_dep)
    def get_doctor(workspace: str | None = Query(default=None)) -> dict[str, Any]:
        ws = Path(workspace) if workspace else Path.cwd()
        return run_doctor(workspace=ws, home=rill_home)

    @app.get("/api/v1/config", dependencies=auth_dep)
    def get_config(workspace: str | None = Query(default=None)) -> dict[str, Any]:
        ws = Path(workspace) if workspace else Path.cwd()
        return resolve_config(workspace=ws, home=rill_home)

    @app.put("/api/v1/config/{key}", dependencies=auth_dep)
    def put_config(
        key: str,
        payload: UpdateConfigPayload,
        workspace: str | None = Query(default=None),
    ) -> dict[str, Any]:
        if key not in CONFIG_DEFAULTS:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown config key {key!r}. Supported: {', '.join(sorted(CONFIG_DEFAULTS))}",
            )
        try:
            val = _coerce_config_value(key, payload.value)
            if key == "default_model":
                ws = Path(workspace) if workspace else Path.cwd()
                reg = ModelRegistry(home=rill_home, workspace=ws)
                if reg.get(val) is None:
                    raise ValueError(f"Unknown model alias {val!r}.")
            updated = save_user_config_value(key, val, home=rill_home)
        except (TypeError, ValueError, OverflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "key": key, "value": val, "user_config": updated}

    @app.get("/api/v1/trust", dependencies=auth_dep)
    def list_trust(workspace: str | None = Query(default=None)) -> dict[str, Any]:
        trust = TrustStore(rill_home / "trust.json")
        if workspace:
            ws = Path(workspace).expanduser().resolve()
            return {
                "workspace": str(ws),
                "scopes": trust.scopes_for(ws),
            }
        return {"workspaces": trust.list_trusted()}

    @app.post("/api/v1/trust", dependencies=auth_dep)
    def grant_trust(payload: TrustWorkspacePayload) -> dict[str, Any]:
        scopes = payload.scopes if payload.scopes is not None else list(TRUST_SCOPES)
        bad = [s for s in scopes if s not in TRUST_SCOPES]
        if bad:
            raise HTTPException(status_code=400, detail=f"Unknown trust scope(s): {bad}")
        rec = TrustStore(rill_home / "trust.json").grant(Path(payload.workspace), scopes=scopes, note=payload.note)
        return {"ok": True, "trusted": rec}

    @app.delete("/api/v1/trust", dependencies=auth_dep)
    def revoke_trust(
        workspace: str = Query(..., min_length=1),
        scope: str | None = Query(default=None),
    ) -> dict[str, Any]:
        if scope is not None and scope not in TRUST_SCOPES:
            raise HTTPException(status_code=400, detail=f"Unknown trust scope: {scope!r}")
        trust = TrustStore(rill_home / "trust.json")
        existed = trust.revoke(Path(workspace), scopes=[scope] if scope else None)
        return {
            "ok": True,
            "revoked": existed,
            "workspace": str(Path(workspace).resolve()),
            "remaining_scopes": trust.scopes_for(Path(workspace)),
        }

    # ------------------------------------------------------------------
    # Model Registry (never leaks raw API keys)
    # ------------------------------------------------------------------

    @app.get("/api/v1/models", dependencies=auth_dep)
    def list_models(workspace: str | None = Query(default=None)) -> dict[str, Any]:
        ws = Path(workspace) if workspace else Path.cwd()
        reg = ModelRegistry(home=rill_home, workspace=ws)
        default_alias = reg.get_default_alias()
        models = reg.list_models(include_untrusted_workspace=True)
        rows = []
        for alias, prof in sorted(models.items()):
            has_key = bool(reg.resolve_api_key(prof)) or (not prof.api_key_env and not prof.credential_ref)
            row = prof.to_public_dict(key_configured=has_key)
            row["default"] = alias == default_alias
            row["builtin_alias"] = alias in BUILTIN_MODELS
            row["has_saved_key"] = bool(prof.credential_ref)
            row.pop("credential_ref", None)
            rows.append(row)
        return {"default": default_alias, "models": rows}

    @app.post("/api/v1/models", status_code=status.HTTP_201_CREATED, dependencies=auth_dep)
    def add_model(payload: AddModelPayload, workspace: str | None = Query(default=None)) -> dict[str, Any]:
        ws = Path(workspace) if workspace else Path.cwd()
        reg = ModelRegistry(home=rill_home, workspace=ws)
        if payload.alias.strip() in reg.list_models(include_untrusted_workspace=True):
            raise HTTPException(status_code=409, detail="该别名已存在，请换一个别名或编辑原配置。")
        return _save_model(reg, payload)

    @app.put("/api/v1/models/{alias}", dependencies=auth_dep)
    def edit_model(alias: str, payload: UpdateModelPayload, workspace: str | None = Query(default=None)) -> dict[str, Any]:
        reg = ModelRegistry(home=rill_home, workspace=Path(workspace) if workspace else Path.cwd())
        return _save_model(reg, payload, editing=alias)

    def _save_model(reg: ModelRegistry, payload: AddModelPayload, editing: str | None = None) -> dict[str, Any]:
        if not payload.model.strip() or payload.alias.strip() in {".", "..", "bigmodel"} or any(c in payload.alias for c in "/\\"):
            raise HTTPException(status_code=400, detail="请填写有效的模型 ID 和别名，别名不能包含路径分隔符。")
        has_in = payload.input_price_per_1m is not None
        has_out = payload.output_price_per_1m is not None
        if payload.free and (has_in or has_out or payload.cached_price_per_1m is not None):
            raise HTTPException(status_code=400, detail="Cannot combine free=true with explicit token prices.")
        if has_in != has_out:
            raise HTTPException(
                status_code=400,
                detail="Partial pricing is not allowed; provide both input_price_per_1m and output_price_per_1m, set free=true, or omit both.",
            )
        pricing = None
        if has_in and has_out:
            inp = float(payload.input_price_per_1m)
            out = float(payload.output_price_per_1m)
            cached = float(payload.cached_price_per_1m) if payload.cached_price_per_1m is not None else inp
            pricing = {"input": inp, "cached_input": cached, "output": out}
        try:
            prof = reg.add_model(
                alias=payload.alias,
                model=payload.model,
                api_base=normalize_base(payload.api_base, payload.protocol),
                protocol=payload.protocol,
                api_key_env=payload.api_key_env,
                api_key_value=(payload.api_key or "").strip() or None,
                editing=editing,
                clear_key=isinstance(payload, UpdateModelPayload) and payload.clear_key,
                pricing_per_1m=pricing,
                free=payload.free,
                max_concurrency=payload.max_concurrency,
                default_effort=payload.default_effort,
                description=payload.description,
                set_as_default=payload.set_as_default,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        has_key = bool(reg.resolve_api_key(prof)) or (not prof.api_key_env and not prof.credential_ref)
        result = prof.to_public_dict(key_configured=has_key)
        result.pop("credential_ref", None)
        return {"ok": True, "model": result}

    def _probe(payload: ProviderCheckPayload, model: str | None) -> dict[str, Any]:
        try:
            base = normalize_base(payload.api_base, payload.protocol)
            key = (payload.api_key or "").strip()
            if payload.saved_alias and not key:
                reg = ModelRegistry(home=rill_home, workspace=Path.cwd())
                saved = reg.list_models().get(payload.saved_alias)
                saved_base = normalize_base(saved.api_base, saved.protocol) if saved else ""
                if not saved or saved.source not in {"builtin", "user"} or saved_base != base:
                    raise ValueError("地址已更改或配置不可用，请重新填写密钥。")
                key = reg.resolve_api_key(saved) or ""
                if not key and (saved.api_key_env or saved.credential_ref):
                    raise ValueError("未找到已配置的密钥，请先填写 API Key。")
            return check_provider(base=base, protocol=payload.protocol, key=key, model=model)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @app.post("/api/v1/models/discover", dependencies=auth_dep)
    def discover_models(payload: ProviderCheckPayload) -> dict[str, Any]:
        return _probe(payload, None)

    @app.post("/api/v1/models/test", dependencies=auth_dep)
    def test_model_reply(payload: ModelTestPayload) -> dict[str, Any]:
        return _probe(payload, payload.model)

    @app.delete("/api/v1/models/{alias}", dependencies=auth_dep)
    def remove_model(alias: str, workspace: str | None = Query(default=None)) -> dict[str, Any]:
        ws = Path(workspace) if workspace else Path.cwd()
        reg = ModelRegistry(home=rill_home, workspace=ws)
        if not reg.remove_model(alias):
            raise HTTPException(status_code=404, detail=f"Custom model {alias!r} not found.")
        return {"ok": True, "removed": alias}

    @app.post("/api/v1/models/{alias}/default", dependencies=auth_dep)
    def set_default_model(alias: str, workspace: str | None = Query(default=None)) -> dict[str, Any]:
        ws = Path(workspace) if workspace else Path.cwd()
        reg = ModelRegistry(home=rill_home, workspace=ws)
        try:
            chosen = reg.set_default(alias)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return {"ok": True, "default": chosen}

    # ------------------------------------------------------------------
    # Tasks, Lifecycle, Events, SSE Stream, Dual-Graph, Goal, Team, Files
    # ------------------------------------------------------------------

    @app.get("/api/v1/tasks", dependencies=auth_dep)
    def list_tasks(
        task_status: str | None = Query(default=None, alias="status"),
        group: str | None = Query(default=None, pattern="^(all|automation|history)$"),
        kind: str | None = Query(default=None, pattern="^(run|campaign)$"),
        interaction_mode: str | None = Query(default=None, pattern="^(chat|autonomous)$"),
        q: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        """Server-side filtered, paginated task list (fields `count/tasks` kept for compatibility)."""
        return svc.store.query_tasks(
            status=task_status,
            group=None if group in (None, "all") else group,
            kind=kind,
            interaction_mode=interaction_mode,
            q=q,
            limit=limit,
            offset=offset,
        )

    @app.post("/api/v1/tasks", status_code=status.HTTP_201_CREATED, dependencies=auth_dep)
    def create_task(payload: CreateTaskPayload) -> dict[str, Any]:
        req = TaskRequest(
            task=payload.task,
            workdir=Path(payload.workdir),
            kind=payload.kind,
            interaction_mode=payload.interaction_mode,
            source_chat_id=payload.source_chat_id,
            deliverable=payload.deliverable,
            acceptance=payload.acceptance,
            delivery_checks=([c.model_dump(exclude_unset=True) for c in payload.delivery_checks]
                             if payload.delivery_checks is not None else None),
            title=payload.title,
            session_dir=Path(payload.session_dir) if payload.session_dir else None,
            out_dir=Path(payload.out_dir) if payload.out_dir else None,
            profile=payload.profile,
            mode=payload.mode,
            provider=payload.provider,
            model=payload.model,
            effort=payload.effort,
            sandbox=payload.sandbox,
            docker_image=payload.docker_image,
            airgap=payload.airgap,
            egress_allow=list(payload.egress_allow),
            extra_mounts=list(payload.extra_mounts),
            shell=payload.shell,
            max_turns=payload.max_turns,
            max_wall_s=payload.max_wall_s,
            max_total_cost=payload.max_total_cost,
            max_subagents=payload.max_subagents,
            enable_subagent=payload.enable_subagent,
            enable_goal_tool=payload.enable_goal_tool,
            enable_team_tool=payload.enable_team_tool,
            settlement_enabled=payload.settlement_enabled,
            settlement_max_turns=payload.settlement_max_turns,
            memory_path=Path(payload.memory_path) if payload.memory_path else None,
            feature_overrides=dict(payload.feature_overrides),
            wave_max_wall_s=payload.wave_max_wall_s,
            wave_max_turns=payload.wave_max_turns,
            max_waves=payload.max_waves,
            stall_timeout_s=payload.stall_timeout_s,
            stuck_hard_stop=payload.stuck_hard_stop,
            resume=payload.resume,
            enable_extensions=payload.enable_extensions,
        )
        try:
            if req.interaction_mode == "autonomous":
                return queue.enqueue(req)
            return svc.start_task(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/v1/tasks/{task_id}/pause", dependencies=auth_dep)
    def pause_task(task_id: str) -> dict[str, Any]:
        try:
            return svc.pause_task(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/tasks/{task_id}/resume", dependencies=auth_dep)
    def resume_task(task_id: str) -> dict[str, Any]:
        try:
            return queue.resume(task_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/tasks/{task_id}/accept", dependencies=auth_dep)
    def accept_delivery(task_id: str) -> dict[str, Any]:
        try:
            return svc.accept_delivery(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/v1/tasks/{task_id}", dependencies=auth_dep)
    def get_task(task_id: str) -> dict[str, Any]:
        try:
            return svc.get_snapshot(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.get("/api/v1/tasks/{task_id}/events", dependencies=auth_dep)
    def get_task_events(
        task_id: str,
        after_seq: int = Query(default=0, ge=0),
        event_type: list[str] | None = Query(default=None, alias="type"),
        limit: int | None = Query(default=None, ge=1, le=5000),
    ) -> dict[str, Any]:
        if svc.store.get_entry(task_id) is None:
            raise HTTPException(status_code=404, detail=f"Unknown task_id: {task_id!r}")
        evs = svc.store.get_events(
            task_id,
            after_seq=after_seq,
            event_types=(event_type or None),
            limit=limit,
        )
        return {
            "task_id": task_id,
            "count": len(evs),
            "last_seq": evs[-1].seq if evs else after_seq,
            "events": [e.to_dict() for e in evs],
        }

    @app.get("/api/v1/tasks/{task_id}/stream", dependencies=auth_dep)
    async def stream_events(
        task_id: str,
        after_seq: int = Query(default=0, ge=0),
        event_type: list[str] | None = Query(default=None, alias="type"),
        follow: bool = Query(default=True),
        close_on_terminal: bool = Query(default=False),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        if svc.store.get_entry(task_id) is None:
            raise HTTPException(status_code=404, detail=f"Unknown task_id: {task_id!r}")
        cursor = parse_last_event_id(last_event_id, after_seq)
        type_filter = set(event_type) if event_type else None
        gen = stream_task_events(
            svc,
            task_id,
            after_seq=cursor,
            event_types=type_filter,
            follow=follow,
            close_on_terminal=close_on_terminal,
            heartbeat_s=sse_heartbeat_s,
            poll_s=sse_poll_s,
        )
        return StreamingResponse(
            gen,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/v1/tasks/{task_id}/graph", dependencies=auth_dep)
    def get_task_graph(task_id: str) -> dict[str, Any]:
        try:
            return svc.store.build_dual_graph(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.get("/api/v1/tasks/{task_id}/goal", dependencies=auth_dep)
    def get_task_goal(task_id: str) -> dict[str, Any]:
        if svc.store.get_entry(task_id) is None:
            raise HTTPException(status_code=404, detail=f"Unknown task_id: {task_id!r}")
        gpath = svc.store.resolve_goal_path(task_id)
        if gpath is None or not gpath.is_file():
            raise HTTPException(status_code=404, detail=f"No goal.json found for task {task_id!r}")
        store = GoalStore(gpath)
        return {"task_id": task_id, "goal": store.load(), "summary": store.summary()}

    @app.post("/api/v1/tasks/{task_id}/goal/decision", dependencies=auth_dep)
    def decide_goal_proposal(task_id: str, payload: GoalDecisionPayload) -> dict[str, Any]:
        if svc.store.get_entry(task_id) is None:
            raise HTTPException(status_code=404, detail=f"Unknown task_id: {task_id!r}")
        try:
            return svc.approve_goal_proposal(task_id, proposal_id=payload.proposal_id,
                                             approve=payload.approve, note=payload.note)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/v1/tasks/{task_id}/goal/revise", dependencies=auth_dep)
    def revise_task_goal(task_id: str, payload: GoalRevisePayload) -> dict[str, Any]:
        if svc.store.get_entry(task_id) is None:
            raise HTTPException(status_code=404, detail=f"Unknown task_id: {task_id!r}")
        try:
            return svc.revise_goal(
                task_id,
                objective=payload.objective,
                scope=payload.scope,
                note=payload.note,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/v1/tasks/{task_id}/team", dependencies=auth_dep)
    def get_task_team(task_id: str) -> dict[str, Any]:
        entry = svc.store.get_entry(task_id)
        if entry is None:
            raise HTTPException(status_code=404, detail=f"Unknown task_id: {task_id!r}")
        sess = Path(entry["session_dir"])
        team_files: list[tuple[str | None, Path]] = [(None, sess / "rill_meta" / "team" / "team_state.json")]
        waves_dir = sess / "waves"
        if waves_dir.is_dir():
            for wdir in sorted(p for p in waves_dir.iterdir() if p.is_dir() and p.name.startswith("wave_")):
                team_files.append((wdir.name, wdir / "rill_meta" / "team" / "team_state.json"))
        members: list[dict[str, Any]] = []
        last_tdata: dict[str, Any] = {}
        for wave_tag, tf in team_files:
            tdata = _read_json_safe(tf)
            if not tdata:
                continue
            last_tdata = tdata
            raw_m = tdata.get("members")
            if isinstance(raw_m, dict):
                for mname, mval in raw_m.items():
                    if isinstance(mval, dict):
                        item = {"name": mname, **mval}
                        if wave_tag:
                            item.setdefault("wave", wave_tag)
                        members.append(item)
            elif isinstance(raw_m, list):
                for mval in raw_m:
                    if isinstance(mval, dict):
                        item = dict(mval)
                        if wave_tag:
                            item.setdefault("wave", wave_tag)
                        members.append(item)
        return {
            "task_id": task_id,
            "members": members,
            "team_state": last_tdata if last_tdata else None,
        }

    @app.post("/api/v1/tasks/{task_id}/steer", dependencies=auth_dep)
    def steer_task_member(task_id: str, payload: TeamSteerPayload) -> dict[str, Any]:
        try:
            return svc.steer_team_member(task_id, payload.member, payload.message)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/v1/tasks/{task_id}/messages", dependencies=auth_dep)
    def send_task_message(task_id: str, payload: SendMessagePayload) -> dict[str, Any]:
        try:
            return svc.send_message(task_id, payload.message)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except InvalidTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/v1/tasks/{task_id}/stop", dependencies=auth_dep)
    def stop_task(task_id: str, payload: StopTaskPayload | None = None) -> dict[str, Any]:
        reason = payload.reason if payload is not None else "user_requested"
        try:
            return svc.stop_task(task_id, reason=reason)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except InvalidTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.get("/api/v1/tasks/{task_id}/artifacts", dependencies=auth_dep)
    def list_task_artifacts(task_id: str) -> dict[str, Any]:
        entry = svc.store.get_entry(task_id)
        if entry is None:
            raise HTTPException(status_code=404, detail=f"Unknown task_id: {task_id!r}")
        sess = Path(entry["session_dir"])
        candidates = [
            "log/result.md",
            "campaign_summary.json",
            "handoff_latest.md",
            "rill_meta/task_state.json",
            "rill_meta/goal.json",
            "rill_meta/budget_ledger.json",
            "rill_meta/surface_map.json",
            "rill_meta/blackboard.json",
            "rill_meta/memory.json",
            "campaign_meta/task_state.json",
            "campaign_meta/goal.json",
            "campaign_meta/blackboard.json",
            "campaign_meta/surface_map.json",
            "campaign_meta/ledger.json",
            "campaign_meta/budget.json",
        ]
        items: list[dict[str, Any]] = []
        for rel in candidates:
            fp = sess / rel
            if fp.is_file():
                st = fp.stat()
                items.append({
                    "path": rel,
                    "root": "session",
                    "size_bytes": st.st_size,
                    "mtime": round(st.st_mtime, 3),
                })
        return {"task_id": task_id, "session_dir": str(sess), "artifacts": items}

    @app.get("/api/v1/tasks/{task_id}/file", dependencies=auth_dep)
    def preview_task_file(
        task_id: str,
        path: str = Query(..., min_length=1),
        root: str = Query(default="workdir", pattern="^(workdir|session)$"),
        max_bytes: int = Query(default=_MAX_PREVIEW_BYTES, ge=1, le=_MAX_PREVIEW_BYTES),
    ) -> dict[str, Any]:
        entry = svc.store.get_entry(task_id)
        if entry is None:
            raise HTTPException(status_code=404, detail=f"Unknown task_id: {task_id!r}")
        base = Path(entry["workdir"]) if root == "workdir" else Path(entry["session_dir"])
        target = _resolve_confined_file(base, path)
        with target.open("rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            raw = fh.read(max_bytes)
        truncated = size > len(raw)
        # A preview may end part-way through a multibyte character.
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        content = decoder.decode(raw, final=not truncated)
        return {
            "task_id": task_id,
            "root": root,
            "path": path,
            "size_bytes": size,
            "truncated": truncated,
            "content": content,
        }

    # ------------------------------------------------------------------
    # Resident worker, global budget, autostart and scheduled tasks
    # ------------------------------------------------------------------

    @app.get("/api/v1/worker/status", dependencies=auth_dep)
    def get_worker_status() -> dict[str, Any]:
        from rill.service.daemon import worker_status

        return worker_status(rill_home)

    @app.post("/api/v1/worker/start", dependencies=auth_dep)
    def post_worker_start(dry_run: bool = Query(default=False)) -> dict[str, Any]:
        from rill.service.daemon import start_worker

        try:
            res = start_worker(rill_home, dry_run=dry_run)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not res.get("ok"):
            raise HTTPException(status_code=409, detail=res.get("error") or "Worker 启动失败")
        return res

    @app.post("/api/v1/worker/stop", dependencies=auth_dep)
    def post_worker_stop(payload: WorkerStopPayload | None = None) -> dict[str, Any]:
        from rill.service.daemon import stop_worker

        body = payload or WorkerStopPayload()
        res = stop_worker(rill_home, timeout_s=body.timeout_s, force=body.force)
        return res

    @app.post("/api/v1/worker/restart", dependencies=auth_dep)
    def post_worker_restart(payload: WorkerStopPayload | None = None) -> dict[str, Any]:
        from rill.service.daemon import restart_worker

        body = payload or WorkerStopPayload()
        res = restart_worker(rill_home, stop_timeout_s=body.timeout_s)
        if not res.get("ok"):
            raise HTTPException(status_code=409, detail=(res.get("start") or {}).get("error") or "Worker 重启失败")
        return res

    @app.get("/api/v1/worker/logs", dependencies=auth_dep)
    def get_worker_logs(lines: int = Query(default=200, ge=1, le=2000)) -> dict[str, Any]:
        from rill.service.daemon import read_worker_log, worker_log_path

        return {"path": str(worker_log_path(rill_home)), "lines": read_worker_log(rill_home, lines=lines)}

    @app.get("/api/v1/worker/config", dependencies=auth_dep)
    def get_worker_config() -> dict[str, Any]:
        from rill.service.worker_config import load_worker_config, worker_config_path

        try:
            cfg = load_worker_config(rill_home)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"config": cfg, "path": str(worker_config_path(rill_home))}

    @app.put("/api/v1/worker/config", dependencies=auth_dep)
    def put_worker_config(payload: WorkerConfigPayload) -> dict[str, Any]:
        from rill.service.worker_config import load_worker_config, update_worker_config

        patch = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
        if not patch:
            raise HTTPException(status_code=400, detail="没有提供要更新的配置项。")
        try:
            cfg = update_worker_config(rill_home, patch, base=load_worker_config(rill_home))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "config": cfg, "restart_required": True}

    @app.get("/api/v1/worker/autostart", dependencies=auth_dep)
    def get_worker_autostart() -> dict[str, Any]:
        from rill.service.autostart import admin_required, autostart_plan, autostart_status

        plan = autostart_plan(rill_home)
        plan_files = plan.get("files") or {}
        try:
            status_view = autostart_status(rill_home)
        except Exception as exc:  # noqa: BLE001 - read-only status must not break the page
            status_view = {"supported": plan.get("supported", False), "installed": False, "enabled": False,
                           "detail": f"状态查询失败：{exc}"}
        return {
            "status": status_view,
            "plan": {
                "platform": plan.get("platform"),
                "supported": plan.get("supported"),
                "method": plan.get("method"),
                "target": plan.get("target"),
                "admin_required": admin_required(plan.get("platform")),
                "files": list(plan_files.keys()) if isinstance(plan_files, dict) else list(plan_files),
            },
        }

    @app.post("/api/v1/worker/autostart/enable", dependencies=auth_dep)
    def post_worker_autostart_enable(payload: AutostartActionPayload | None = None) -> dict[str, Any]:
        from rill.service.autostart import enable_autostart

        body = payload or AutostartActionPayload()
        try:
            return enable_autostart(rill_home, dry_run=body.dry_run)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/worker/autostart/disable", dependencies=auth_dep)
    def post_worker_autostart_disable(payload: AutostartActionPayload | None = None) -> dict[str, Any]:
        from rill.service.autostart import disable_autostart

        body = payload or AutostartActionPayload()
        try:
            return disable_autostart(rill_home, dry_run=body.dry_run)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/budget", dependencies=auth_dep)
    def get_budget() -> dict[str, Any]:
        from rill.core.budget import GlobalBudgetLedger
        from rill.service.worker_config import load_worker_config

        ledger = GlobalBudgetLedger.from_home(rill_home)
        try:
            settings = load_worker_config(rill_home)["budget"]
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"summary": ledger.summary(), "settings": settings}

    @app.put("/api/v1/budget", dependencies=auth_dep)
    def put_budget(payload: BudgetUpdatePayload) -> dict[str, Any]:
        from rill.core.budget import GlobalBudgetLedger
        from rill.service.worker_config import load_worker_config, update_worker_config

        patch = payload.model_dump(exclude_unset=True)
        if not patch:
            raise HTTPException(status_code=400, detail="没有提供要更新的预算配置项。")
        try:
            cfg = update_worker_config(rill_home, {"budget": patch}, base=load_worker_config(rill_home))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "summary": GlobalBudgetLedger.from_home(rill_home).summary(), "settings": cfg["budget"]}

    @app.get("/api/v1/budget/entries", dependencies=auth_dep)
    def get_budget_entries(
        limit: int = Query(default=200, ge=1, le=1000),
        day: str | None = Query(default=None, pattern="^\\d{4}-\\d{2}-\\d{2}$"),
    ) -> dict[str, Any]:
        from rill.core.budget import GlobalBudgetLedger

        ledger = GlobalBudgetLedger.from_home(rill_home)
        return {"entries": ledger.entries(limit=limit, day=day), "summary": ledger.summary()}

    @app.get("/api/v1/schedules", dependencies=auth_dep)
    def list_schedules() -> dict[str, Any]:
        rows = [scheduler.details(s["schedule_id"]) for s in sched_store.list_schedules()]
        return {"count": len(rows), "schedules": rows}

    @app.post("/api/v1/schedules", status_code=status.HTTP_201_CREATED, dependencies=auth_dep)
    def create_schedule(payload: SchedulePayload) -> dict[str, Any]:
        data = payload.model_dump(exclude_unset=True)
        try:
            sched = sched_store.create(data)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return scheduler.details(sched["schedule_id"])

    @app.get("/api/v1/schedules/{schedule_id}", dependencies=auth_dep)
    def get_schedule(schedule_id: str) -> dict[str, Any]:
        try:
            return scheduler.details(schedule_id)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.put("/api/v1/schedules/{schedule_id}", dependencies=auth_dep)
    def update_schedule(schedule_id: str, payload: SchedulePayload) -> dict[str, Any]:
        patch = payload.model_dump(exclude_unset=True)
        patch.pop("schedule_id", None)
        try:
            sched_store.update(schedule_id, patch)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return scheduler.details(schedule_id)

    @app.delete("/api/v1/schedules/{schedule_id}", dependencies=auth_dep)
    def delete_schedule(schedule_id: str) -> dict[str, Any]:
        try:
            existed = sched_store.delete(schedule_id)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if not existed:
            raise HTTPException(status_code=404, detail=f"Unknown schedule_id: {schedule_id!r}")
        return {"ok": True, "removed": schedule_id}

    @app.post("/api/v1/schedules/{schedule_id}/enable", dependencies=auth_dep)
    def enable_schedule(schedule_id: str) -> dict[str, Any]:
        try:
            sched_store.set_enabled(schedule_id, True)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return scheduler.details(schedule_id)

    @app.post("/api/v1/schedules/{schedule_id}/disable", dependencies=auth_dep)
    def disable_schedule(schedule_id: str) -> dict[str, Any]:
        try:
            sched_store.set_enabled(schedule_id, False)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return scheduler.details(schedule_id)

    @app.post("/api/v1/schedules/{schedule_id}/run", dependencies=auth_dep)
    def run_schedule_now(schedule_id: str, force: bool = Query(default=False)) -> dict[str, Any]:
        try:
            return scheduler.manual_run(schedule_id, force=force)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/v1/schedules/{schedule_id}/runs", dependencies=auth_dep)
    def get_schedule_runs(schedule_id: str) -> dict[str, Any]:
        try:
            details = scheduler.details(schedule_id)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"schedule_id": schedule_id, "runs_count": details["runs_count"], "runs": details["runs"]}

    # Extensions: Skills & Declarative Plugins (v1)
    # ------------------------------------------------------------------

    def _ext_ws_path(workspace: str | None) -> Path:
        # Never treat the server's startup directory as the task workspace.
        if workspace is None or not str(workspace).strip():
            raise HTTPException(status_code=400, detail="workspace is required for extension operations")
        return Path(workspace).expanduser().resolve()

    @app.get("/api/v1/extensions", dependencies=auth_dep)
    def list_extensions(workspace: str = Query(..., min_length=1)) -> dict[str, Any]:
        ws = _ext_ws_path(workspace)
        plug_reg = PluginRegistry(home=rill_home, workspace=ws)
        skill_reg = SkillRegistry(home=rill_home, workspace=ws)
        trust = TrustStore(rill_home / "trust.json")
        plugin_entries = plug_reg.list_plugin_entries()
        effective_plugins = [p for p in plugin_entries if p.effective]
        skill_entries = skill_reg.list_skill_entries(plugins=effective_plugins)
        mcp_declared = sum(len(p.mcp_server_names) for p in effective_plugins)
        mcp_enabled = sum(len(p.mcp_server_names) for p in effective_plugins if p.active)
        return {
            "workspace": str(ws),
            "trusted_scopes": [s for s in ("skills", "plugins") if trust.is_trusted(ws, s)],
            "trusted_skills": trust.is_trusted(ws, "skills"),
            "trusted_plugins": trust.is_trusted(ws, "plugins"),
            "trusted_mcp": trust.is_trusted(ws, "mcp"),
            "mcp": {
                "declared_count": mcp_declared,
                "enabled_count": mcp_enabled,
                "callable_count": 0,
                "runtime_available": False,
            },
            "skills": [s.to_public_dict() for s in skill_entries if s.effective],
            "skill_entries": [s.to_public_dict() for s in skill_entries],
            "plugins": [p.to_public_dict() for p in effective_plugins],
            "plugin_entries": [p.to_public_dict() for p in plugin_entries],
            "rule_report": plug_reg.rules_report(effective_plugins),
        }

    @app.post("/api/v1/extensions/trust", dependencies=auth_dep)
    def grant_extension_trust(payload: TrustWorkspacePayload) -> dict[str, Any]:
        scopes = payload.scopes or []
        if not scopes:
            raise HTTPException(status_code=400, detail="Select at least one extension trust scope.")
        bad = [scope for scope in scopes if scope not in ("skills", "plugins")]
        if bad:
            raise HTTPException(
                status_code=400,
                detail=f"Extension trust only accepts skills/plugins scopes, got: {bad}",
            )
        rec = TrustStore(rill_home / "trust.json").grant(
            _ext_ws_path(payload.workspace), scopes=scopes, note=payload.note
        )
        return {"ok": True, "trusted": rec}

    @app.delete("/api/v1/extensions/trust", dependencies=auth_dep)
    def revoke_extension_trust(
        workspace: str = Query(..., min_length=1),
        scope: str = Query(...),
    ) -> dict[str, Any]:
        if scope not in ("skills", "plugins"):
            raise HTTPException(status_code=400, detail="Extension trust only accepts skills/plugins scopes.")
        ws = _ext_ws_path(workspace)
        trust = TrustStore(rill_home / "trust.json")
        revoked = trust.revoke(ws, scopes=[scope])
        return {"ok": True, "revoked": revoked, "workspace": str(ws), "scopes": trust.scopes_for(ws)}

    @app.get("/api/v1/extensions/skills/{name}", dependencies=auth_dep)
    def get_skill_detail(name: str, workspace: str = Query(..., min_length=1)) -> dict[str, Any]:
        ws = _ext_ws_path(workspace)
        sk = SkillRegistry(home=rill_home, workspace=ws).get(name, include_untrusted=True)
        if sk is None:
            raise HTTPException(status_code=404, detail=f"Unknown skill: {name!r}")
        return {"skill": sk.to_public_dict(include_body=True)}

    @app.post("/api/v1/extensions/skills/{name}/toggle", dependencies=auth_dep)
    def toggle_skill(
        name: str,
        payload: ToggleExtensionPayload,
        workspace: str = Query(..., min_length=1),
        source: str | None = Query(default=None),
    ) -> dict[str, Any]:
        ws = _ext_ws_path(workspace)
        try:
            updated = SkillRegistry(home=rill_home, workspace=ws).set_enabled(
                name, enabled=payload.enabled, source=source
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"ok": True, "skill": updated.to_public_dict()}

    @app.post("/api/v1/extensions/skills/install", dependencies=auth_dep)
    def install_skill(
        payload: InstallExtensionPayload,
        workspace: str = Query(..., min_length=1),
    ) -> dict[str, Any]:
        ws = _ext_ws_path(workspace)
        try:
            installed = SkillRegistry(home=rill_home, workspace=ws).install_from_dir(
                Path(payload.source_path), overwrite=payload.overwrite
            )
        except ExtensionConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "skill": installed.to_public_dict()}

    @app.delete("/api/v1/extensions/skills/{name}", dependencies=auth_dep)
    def remove_skill(name: str, workspace: str = Query(..., min_length=1)) -> dict[str, Any]:
        ws = _ext_ws_path(workspace)
        try:
            removed = SkillRegistry(home=rill_home, workspace=ws).remove(name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not removed:
            raise HTTPException(status_code=404, detail=f"User skill {name!r} not found.")
        return {"ok": True, "removed": name}

    @app.post("/api/v1/extensions/plugins/{name}/toggle", dependencies=auth_dep)
    def toggle_plugin(
        name: str,
        payload: ToggleExtensionPayload,
        workspace: str = Query(..., min_length=1),
        source: str | None = Query(default=None),
    ) -> dict[str, Any]:
        ws = _ext_ws_path(workspace)
        try:
            updated = PluginRegistry(home=rill_home, workspace=ws).set_enabled(
                name, enabled=payload.enabled, source=source
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"ok": True, "plugin": updated.to_public_dict()}

    @app.post("/api/v1/extensions/plugins/install", dependencies=auth_dep)
    def install_plugin(
        payload: InstallExtensionPayload,
        workspace: str = Query(..., min_length=1),
    ) -> dict[str, Any]:
        ws = _ext_ws_path(workspace)
        try:
            installed = PluginRegistry(home=rill_home, workspace=ws).install_from_dir(
                Path(payload.source_path), overwrite=payload.overwrite
            )
        except ExtensionConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "plugin": installed.to_public_dict()}

    @app.delete("/api/v1/extensions/plugins/{name}", dependencies=auth_dep)
    def remove_plugin(name: str, workspace: str = Query(..., min_length=1)) -> dict[str, Any]:
        ws = _ext_ws_path(workspace)
        try:
            removed = PluginRegistry(home=rill_home, workspace=ws).remove(name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not removed:
            raise HTTPException(status_code=404, detail=f"User plugin {name!r} not found.")
        return {"ok": True, "removed": name}

    # ------------------------------------------------------------------
    # Optional Static Frontend Mount (populated in PR #4)
    # ------------------------------------------------------------------

    if has_static_ui:
        assets_dir = resolved_static / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="workbench-assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        def serve_spa(full_path: str):
            if full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="API route not found.")
            cand = (resolved_static / full_path).resolve()
            try:
                cand.relative_to(resolved_static)
            except ValueError:
                raise HTTPException(status_code=403, detail="Forbidden")
            if full_path and cand.is_file():
                return FileResponse(cand)
            return FileResponse(resolved_static / "index.html")
    else:
        @app.get("/", include_in_schema=False)
        def landing() -> JSONResponse:
            return JSONResponse({
                "service": "rill-workbench",
                "version": __version__,
                "status": "api_ready",
                "static_ui_ready": False,
                "docs": "/docs",
                "health": "/api/v1/health",
            })

    return app
