"""User-facing CLI entry point for Rill (`rill run|campaign|models|config|memory|report|doctor|ui`)."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from rill._version import __version__
from rill.campaign import CampaignConfig, run_campaign
from rill.config.models import ModelRegistry, SUPPORTED_PROTOCOLS
from rill.config.settings import (
    CONFIG_DEFAULTS,
    TRUST_SCOPES,
    TrustStore,
    init_user_config,
    resolve_config,
    save_user_config_value,
)
from rill.doctor import format_doctor_text, run_doctor
from rill.memory import dispatch_memory, register_memory_subparsers
from rill.profiles import resolve_profile
from rill.reporting import main as reporting_main
from rill.runner import FeatureConfig, RunSpec, run_agent
from rill.service import RillService, TaskRequest


def _coerce_config_value(key: str, raw: str) -> Any:
    default = CONFIG_DEFAULTS[key]
    if isinstance(default, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(default, int):
        return int(raw)
    if isinstance(default, float):
        return float(raw)
    return raw


def _resolve_budget_cap(cli_value: float | None, cfg_values: dict[str, Any], *, fallback: float) -> float:
    """Resolve USD budget cap without ever treating explicit 0.0 as falsy."""
    raw = cli_value if cli_value is not None else cfg_values.get("max_total_cost_usd")
    val = float(fallback) if raw is None else float(raw)
    if val < 0.0:
        raise SystemExit("Budget cap (--max-total-cost / RILL_MAX_TOTAL_COST) cannot be negative.")
    return val


def _cmd_run(args: argparse.Namespace) -> int:
    if args.max_total_cost is not None and float(args.max_total_cost) < 0.0:
        print("Budget cap (--max-total-cost) cannot be negative.", file=sys.stderr)
        return 2
    svc = RillService(run_executor=run_agent, campaign_executor=run_campaign)
    req = TaskRequest(
        task=args.task,
        workdir=Path(args.workdir),
        kind="run",
        session_dir=Path(args.session_dir) if args.session_dir else None,
        profile=args.profile,
        mode=args.mode,
        provider=args.provider,
        model=args.model,
        effort=args.effort,
        sandbox=args.sandbox,
        docker_image=args.docker_image,
        airgap=(True if args.airgap else None),
        egress_allow=list(args.egress_allow or []),
        extra_mounts=list(args.extra_mount or []),
        shell=args.shell,
        max_turns=args.max_turns,
        max_wall_s=args.max_wall_s,
        max_total_cost=args.max_total_cost,
        max_subagents=args.max_subagents,
        enable_subagent=bool(args.subagent),
        enable_goal_tool=args.goal_tool,
        enable_team_tool=args.team_tool,
        settlement_enabled=args.settlement,
        settlement_max_turns=args.settlement_max_turns,
        memory_path=Path(args.memory_file) if args.memory_file else None,
        enable_extensions=not bool(args.no_extensions),
        feature_overrides={
            "cognitive_state": bool(args.cognitive_state),
            "coverage_ledger": bool(args.coverage_ledger),
            "stuck_guard": bool(args.stuck_guard),
            "verifier": bool(args.verifier),
            "tier_router": bool(args.tier_router),
            "surface_map": bool(args.surface_map),
            "context_pruner": bool(args.context_pruner),
        },
    )
    try:
        res = svc.run_task(req)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({k: v for k, v in res.items() if k != "reply"}, indent=2, ensure_ascii=False))
    if res.get("reply"):
        print("\n--- FINAL REPLY ---\n")
        print(res["reply"])
    return int(res.get("exit_code") or 0)


def _cmd_campaign(args: argparse.Namespace) -> int:
    if args.max_total_cost is not None and float(args.max_total_cost) < 0.0:
        print("Budget cap (--max-total-cost) cannot be negative.", file=sys.stderr)
        return 2
    svc = RillService(run_executor=run_agent, campaign_executor=run_campaign)
    airgap: bool | None = False if args.allow_unrestricted_egress else (True if (args.airgap or args.egress_allow) else None)
    req = TaskRequest(
        task=args.task,
        workdir=Path(args.workdir),
        kind="campaign",
        out_dir=Path(args.out_dir) if args.out_dir else None,
        profile=args.profile,
        mode=args.mode,
        provider=args.provider,
        model=args.model,
        effort=args.effort,
        sandbox=args.sandbox,
        docker_image=args.docker_image,
        airgap=airgap,
        egress_allow=list(args.egress_allow or []),
        extra_mounts=list(args.extra_mount or []),
        max_wall_s=args.max_total_wall_s,
        max_total_cost=args.max_total_cost,
        wave_max_wall_s=args.wave_max_wall_s,
        wave_max_turns=(args.wave_max_turns if (args.wave_max_turns and args.wave_max_turns > 0) else None),
        max_waves=args.max_waves,
        stall_timeout_s=args.stall_timeout_s,
        max_subagents=args.max_subagents,
        stuck_hard_stop=args.stuck_hard_stop,
        resume=bool(args.resume),
        enable_goal_tool=bool(args.goal_tool),
        enable_team_tool=bool(args.team_tool),
        settlement_enabled=bool(args.settlement),
        settlement_max_turns=args.settlement_max_turns,
        memory_path=Path(args.memory_file) if args.memory_file else None,
        enable_extensions=not bool(args.no_extensions),
    )
    try:
        summary = svc.run_task(req)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def _cmd_tasks(args: argparse.Namespace) -> int:
    svc = RillService()
    action = args.tasks_cmd
    try:
        if action == "list":
            rows = svc.store.list_tasks(status=args.status, limit=args.limit)
            if args.json:
                print(json.dumps({"count": len(rows), "tasks": rows}, indent=2, ensure_ascii=False))
            else:
                if not rows:
                    print("No recorded tasks.")
                for r in rows:
                    print(
                        f"{r['task_id']:18s} {str(r.get('status') or ''):16s} "
                        f"{str(r.get('profile') or ''):10s} {str(r.get('provider_alias') or ''):12s} {r.get('title', '')}"
                    )
            return 0
        if action == "show":
            snap = svc.get_snapshot(args.task_id)
            print(json.dumps(snap, indent=2, ensure_ascii=False))
            return 0
        if action == "events":
            evs = svc.store.get_events(
                args.task_id,
                after_seq=args.since,
                event_types=(args.type or None),
                limit=args.limit,
            )
            if args.sse:
                for ev in evs:
                    print(ev.to_sse(), end="")
            else:
                print(json.dumps({"count": len(evs), "events": [e.to_dict() for e in evs]}, indent=2, ensure_ascii=False))
            return 0
        if action == "graph":
            g = svc.store.build_dual_graph(args.task_id)
            print(json.dumps(g, indent=2, ensure_ascii=False))
            return 0
        if action == "goal":
            if args.approve or args.reject:
                if not args.proposal_id:
                    raise ValueError("Read the pending proposal with 'rill tasks goal TASK_ID' and pass --proposal-id ID")
                res = svc.approve_goal_proposal(args.task_id, proposal_id=args.proposal_id,
                                                approve=bool(args.approve), note=args.note or "")
            elif args.revise:
                res = svc.revise_goal(args.task_id, objective=args.revise, note=args.note or "")
            else:
                gpath = svc.store.resolve_goal_path(args.task_id)
                if gpath is None:
                    raise FileNotFoundError(f"No goal.json found for task {args.task_id!r}")
                from rill.core.goal import GoalStore
                res = {"task_id": args.task_id, "goal": GoalStore(gpath).load()}
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if action == "steer":
            res = svc.steer_team_member(args.task_id, args.member, args.message)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if action in ("recover", "resume", "pause"):
            from rill.service.worker import AutomationQueue
            if action == "recover":
                res = {"relaunched": AutomationQueue(svc).recover()}
            elif action == "resume":
                res = AutomationQueue(svc).resume(args.task_id)
            else:
                res = svc.pause_task(args.task_id)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if action == "stop":
            res = svc.stop_task(args.task_id, reason=args.reason or "user_requested")
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
    except (KeyError, FileNotFoundError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 1


def _cmd_models(args: argparse.Namespace) -> int:
    ws = Path(args.workspace) if getattr(args, "workspace", None) else Path.cwd()
    reg = ModelRegistry(workspace=ws)
    action = args.models_cmd

    if action == "list":
        default_alias = reg.get_default_alias()
        models = reg.list_models(include_untrusted_workspace=True)
        rows = []
        for alias, prof in sorted(models.items()):
            has_key = bool(reg.resolve_api_key(prof)) or (not prof.api_key_env and not prof.credential_ref)
            row = prof.to_public_dict(key_configured=has_key)
            row["default"] = alias == default_alias
            rows.append(row)
        if args.json:
            print(json.dumps({"default": default_alias, "models": rows}, indent=2, ensure_ascii=False))
        else:
            for r in rows:
                star = "*" if r["default"] else " "
                ready = "ready" if r["key_configured"] else f"needs {r['api_key_env'] or 'key'}"
                print(
                    f"{star} {r['alias']:14s} model={r['model']:22s} proto={r['protocol']:16s} "
                    f"src={r['source']:10s} [{ready}] {r['api_base']}"
                )
        return 0

    if action == "show":
        prof = reg.get(args.alias)
        if prof is None:
            print(f"Unknown model alias: {args.alias}", file=sys.stderr)
            return 1
        has_key = bool(reg.resolve_api_key(prof)) or (not prof.api_key_env and not prof.credential_ref)
        print(json.dumps(prof.to_public_dict(key_configured=has_key), indent=2, ensure_ascii=False))
        return 0

    if action == "add":
        pricing = None
        has_in = args.input_price is not None
        has_out = args.output_price is not None
        if args.free and (has_in or has_out or args.cached_price is not None):
            print("Cannot combine --free with explicit token prices.", file=sys.stderr)
            return 2
        if has_in != has_out:
            print(
                "Partial pricing is not allowed on `rill models add` (prevents cost underestimation). "
                "Provide both --input-price and --output-price, pass --free for zero-cost local models, "
                "or omit both for unknown pricing.",
                file=sys.stderr,
            )
            return 2
        if has_in and has_out:
            inp = float(args.input_price)
            out = float(args.output_price)
            cached = float(args.cached_price) if args.cached_price is not None else inp
            pricing = {"input": inp, "cached_input": cached, "output": out}
        prof = reg.add_model(
            alias=args.alias,
            model=args.model,
            api_base=args.api_base,
            protocol=args.protocol,
            api_key_env=args.api_key_env or "",
            api_key_value=args.api_key,
            pricing_per_1m=pricing,
            free=bool(args.free),
            max_concurrency=args.max_concurrency,
            default_effort=args.effort,
            description=args.description or "",
            set_as_default=args.set_default,
        )
        print(json.dumps({"ok": True, "added": prof.to_public_dict(key_configured=bool(reg.resolve_api_key(prof)))}, indent=2, ensure_ascii=False))
        return 0

    if action == "remove":
        removed = reg.remove_model(args.alias)
        if not removed:
            print(f"Custom model {args.alias!r} not found (built-in models cannot be removed).", file=sys.stderr)
            return 1
        print(json.dumps({"ok": True, "removed": args.alias}, ensure_ascii=False))
        return 0

    if action == "default":
        try:
            chosen = reg.set_default(args.alias)
        except KeyError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps({"ok": True, "default": chosen}, ensure_ascii=False))
        return 0

    if action == "test":
        res = reg.test_model(args.alias, timeout_s=args.timeout)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    return 1


def _cmd_config(args: argparse.Namespace) -> int:
    action = args.config_cmd
    ws = Path(args.workspace) if getattr(args, "workspace", None) else Path.cwd()
    if action == "init":
        info = init_user_config()
        print(json.dumps({"ok": True, **info}, indent=2, ensure_ascii=False))
        return 0
    if action == "show":
        resolved = resolve_config(workspace=ws)
        print(json.dumps(resolved, indent=2, ensure_ascii=False))
        return 0
    if action == "set":
        if args.key not in CONFIG_DEFAULTS:
            print(f"Unknown key {args.key!r}. Supported: {', '.join(sorted(CONFIG_DEFAULTS))}", file=sys.stderr)
            return 1
        val = _coerce_config_value(args.key, args.value)
        if args.key == "default_model":
            reg = ModelRegistry(workspace=ws)
            if reg.get(str(val)) is None:
                print(
                    f"Unknown model alias {val!r}. Available: {', '.join(sorted(reg.list_models().keys()))}",
                    file=sys.stderr,
                )
                return 1
        updated = save_user_config_value(args.key, val)
        print(json.dumps({"ok": True, "key": args.key, "value": val, "user_config": updated}, indent=2, ensure_ascii=False))
        return 0
    if action == "trust":
        scopes = args.scope or list(TRUST_SCOPES)
        rec = TrustStore().grant(ws, scopes=scopes, note=args.note or "")
        print(json.dumps({"ok": True, "trusted": rec}, indent=2, ensure_ascii=False))
        return 0
    if action == "untrust":
        scopes = args.scope or None
        existed = TrustStore().revoke(ws, scopes=scopes)
        print(json.dumps({
            "ok": True,
            "revoked": existed,
            "workspace": str(ws.resolve()),
            "remaining_scopes": TrustStore().scopes_for(ws),
        }, indent=2, ensure_ascii=False))
        return 0
    return 1


def _cmd_skills(args: argparse.Namespace) -> int:
    from rill.extensions.skills import SkillRegistry

    ws = Path(args.workspace) if getattr(args, "workspace", None) else Path.cwd()
    reg = SkillRegistry(workspace=ws)
    action = args.skills_cmd
    try:
        if action == "list":
            items = [s.to_public_dict() for s in reg.list_skills(include_untrusted=True)]
            if args.json:
                print(json.dumps({"count": len(items), "skills": items}, indent=2, ensure_ascii=False))
            else:
                if not items:
                    print("No skills discovered.")
                for r in items:
                    state = "active" if r["active"] else (r["blocked_reason"] or "inactive")
                    print(f"  {r['name']:22s} src={r['source']:18s} [{state:19s}] {r['description']}")
                    for conflict in r.get("conflicts") or []:
                        print(
                            f"    conflict: src={conflict.get('source')} "
                            f"trusted={conflict.get('trusted')} "
                            f"file={conflict.get('skill_file') or conflict.get('root_dir')}"
                        )
            return 0
        if action == "show":
            sk = reg.get(args.name, include_untrusted=True)
            if sk is None:
                print(f"Unknown skill: {args.name}", file=sys.stderr)
                return 1
            print(json.dumps(sk.to_public_dict(include_body=True), indent=2, ensure_ascii=False))
            return 0
        if action in ("enable", "disable"):
            updated = reg.set_enabled(
                args.name,
                enabled=(action == "enable"),
                source=getattr(args, "source", None),
                global_scope=bool(getattr(args, "global_scope", False)),
            )
            print(json.dumps({"ok": True, "skill": updated.to_public_dict()}, indent=2, ensure_ascii=False))
            return 0
        if action == "install":
            installed = reg.install_from_dir(Path(args.path), overwrite=bool(args.overwrite))
            print(json.dumps({"ok": True, "installed": installed.to_public_dict()}, indent=2, ensure_ascii=False))
            return 0
        if action == "remove":
            removed = reg.remove(args.name)
            if not removed:
                print(f"User skill {args.name!r} not found (only user skills under ~/.rill/skills can be removed).", file=sys.stderr)
                return 1
            print(json.dumps({"ok": True, "removed": args.name}, ensure_ascii=False))
            return 0
    except (KeyError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 1


def _cmd_plugins(args: argparse.Namespace) -> int:
    from rill.extensions.plugins import PluginRegistry

    ws = Path(args.workspace) if getattr(args, "workspace", None) else Path.cwd()
    reg = PluginRegistry(workspace=ws)
    action = args.plugins_cmd
    try:
        if action == "list":
            items = [p.to_public_dict() for p in reg.list_plugins(include_untrusted=True)]
            if args.json:
                print(json.dumps({"count": len(items), "plugins": items}, indent=2, ensure_ascii=False))
            else:
                if not items:
                    print("No plugins discovered.")
                for r in items:
                    state = "active" if r["active"] else (r["blocked_reason"] or "inactive")
                    print(
                        f"  {r['name']:22s} v{r['version']:8s} src={r['source']:10s} [{state:19s}] "
                        f"skills={len(r['skills_dirs'])} rules={len(r['rule_files'])} mcp={len(r['mcp_server_names'])}"
                    )
                    for conflict in r.get("conflicts") or []:
                        print(
                            f"    conflict: src={conflict.get('source')} "
                            f"trusted={conflict.get('trusted')} dir={conflict.get('root_dir')}"
                        )
            return 0
        if action == "show":
            pl = reg.get(args.name, include_untrusted=True)
            if pl is None:
                print(f"Unknown plugin: {args.name}", file=sys.stderr)
                return 1
            print(json.dumps(pl.to_public_dict(), indent=2, ensure_ascii=False))
            return 0
        if action in ("enable", "disable"):
            updated = reg.set_enabled(
                args.name,
                enabled=(action == "enable"),
                source=getattr(args, "source", None),
                global_scope=bool(getattr(args, "global_scope", False)),
            )
            print(json.dumps({"ok": True, "plugin": updated.to_public_dict()}, indent=2, ensure_ascii=False))
            return 0
        if action == "install":
            installed = reg.install_from_dir(Path(args.path), overwrite=bool(args.overwrite))
            print(json.dumps({"ok": True, "installed": installed.to_public_dict()}, indent=2, ensure_ascii=False))
            return 0
        if action == "remove":
            removed = reg.remove(args.name)
            if not removed:
                print(f"User plugin {args.name!r} not found (only user plugins under ~/.rill/plugins can be removed).", file=sys.stderr)
                return 1
            print(json.dumps({"ok": True, "removed": args.name}, ensure_ascii=False))
            return 0
    except (KeyError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 1


def _cmd_doctor(args: argparse.Namespace) -> int:
    ws = Path(args.workspace) if args.workspace else Path.cwd()
    rep = run_doctor(workspace=ws)
    if args.json:
        print(json.dumps(rep, indent=2, ensure_ascii=False))
    else:
        print(format_doctor_text(rep))
    return 0 if rep["ok"] else 1


def _cmd_report(args: argparse.Namespace) -> int:
    argv = [args.summary_path]
    if args.workspace:
        argv.extend(["--workspace", args.workspace])
    if args.journal:
        argv.extend(["--journal", args.journal])
    if args.metrics:
        argv.extend(["--metrics", args.metrics])
    for p in args.require_file or []:
        argv.extend(["--require-file", p])
    for p in args.require_json or []:
        argv.extend(["--require-json", p])
    for pair in args.sha256 or []:
        argv.extend(["--sha256", pair[0], pair[1]])
    return reporting_main(argv)


def _cmd_ui(args: argparse.Namespace) -> int:
    try:
        import fastapi  # noqa: F401
        import uvicorn
    except ImportError:
        print(
            "Rill Workbench UI dependencies are optional and not installed.\n"
            'Install them with: pip install "rill-agent[ui]"  (or pip install -e ".[ui]")',
            file=sys.stderr,
        )
        return 2
    from rill.workbench import create_workbench_app, is_loopback_host

    token = (getattr(args, "token", None) or os.environ.get("RILL_UI_TOKEN") or "").strip() or None
    if not is_loopback_host(args.host) and token is None:
        print(
            f"Refusing to bind non-loopback host {args.host!r} without authentication. "
            "Pass --token <secret> or set RILL_UI_TOKEN, or bind to 127.0.0.1.",
            file=sys.stderr,
        )
        return 2
    static_dir = Path(args.static_dir) if getattr(args, "static_dir", None) else None
    from rill.service.worker import AutomationQueue
    app = create_workbench_app(auth_token=token, static_dir=static_dir)
    AutomationQueue(RillService()).recover()
    print(f"Starting Rill Workbench API at http://{args.host}:{args.port} (docs: /docs, health: /api/v1/health)")
    uvicorn.run(app, host=args.host, port=int(args.port), log_level=str(getattr(args, "log_level", "info")))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rill", description="Rill: minimal-intrusion autonomous agent runtime")
    parser.add_argument("--version", action="version", version=f"rill {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # ---- rill run ----
    p_run = sub.add_parser("run", help="Run Rill agent on a workspace")
    p_run.add_argument("--task", required=True, help="Task prompt / initial user goal")
    p_run.add_argument("--workdir", default=".", help="Target workspace directory")
    p_run.add_argument("--session-dir", default=None)
    p_run.add_argument("--mode", choices=["ctf", "audit"], default=None)
    p_run.add_argument("--provider", default=None, help="Configured model alias or provider (default from config)")
    p_run.add_argument("--model", default=None, help="Model alias or explicit API model ID")
    p_run.add_argument("--effort", default=None, help="low | medium | high")
    p_run.add_argument("--max-turns", type=int, default=None)
    p_run.add_argument("--max-wall-s", type=int, default=None, help="Optional wall-clock budget in seconds")
    p_run.add_argument("--sandbox", choices=["local", "docker"], default=None)
    p_run.add_argument("--docker-image", default=None)
    p_run.add_argument("--airgap", action="store_true", help="Run Docker on --internal network with allowlist-only egress proxy")
    p_run.add_argument("--egress-allow", action="append", default=[], help="Additional allowlisted hostname for --airgap proxy")
    p_run.add_argument("--extra-mount", action="append", default=[], help="Extra Docker mount (host:container[:ro])")
    p_run.add_argument("--shell", default=None, help="Optional shell override on Windows")
    p_run.add_argument("--cognitive-state", action="store_true")
    p_run.add_argument("--coverage-ledger", action="store_true")
    p_run.add_argument("--stuck-guard", action="store_true")
    p_run.add_argument("--verifier", action="store_true")
    p_run.add_argument("--tier-router", action="store_true")
    p_run.add_argument("--surface-map", action="store_true")
    p_run.add_argument("--subagent", action="store_true")
    p_run.add_argument("--context-pruner", action="store_true")
    p_run.add_argument("--max-subagents", type=int, default=8)
    p_run.add_argument("--max-total-cost", type=float, default=None)
    p_run.add_argument("--profile", choices=["neutral", "objective", "security"], default=None)
    p_run.add_argument("--goal-tool", action=argparse.BooleanOptionalAction, default=None, help="Enable native `goal` evidence gate")
    p_run.add_argument("--team-tool", action=argparse.BooleanOptionalAction, default=None, help="Enable native self-organizing `team` tool")
    p_run.add_argument("--settlement", action=argparse.BooleanOptionalAction, default=None, help="Enable bounded dual-semantic Settlement")
    p_run.add_argument("--settlement-max-turns", type=int, default=4)
    p_run.add_argument("--memory-file", default=None, help="Revisable exploration memory JSON path ($RILL_MEMORY_FILE)")
    p_run.add_argument("--no-extensions", action="store_true", help="Disable Skills and declarative Plugins for this run")
    p_run.set_defaults(func=_cmd_run)

    # ---- rill campaign ----
    p_camp = sub.add_parser("campaign", help="Run a long-horizon multi-wave campaign with Watchdog and --resume")
    p_camp.add_argument("--task", required=True, help="Mission prompt")
    p_camp.add_argument("--workdir", default=".")
    p_camp.add_argument(
        "--out-dir",
        default=None,
        help="Output directory (default: isolated ~/.rill/tasks/<task_id>; required when using --resume)",
    )
    p_camp.add_argument("--mode", choices=["ctf", "audit"], default=None)
    p_camp.add_argument("--provider", default=None)
    p_camp.add_argument("--model", default=None)
    p_camp.add_argument("--effort", default=None)
    p_camp.add_argument("--sandbox", choices=["local", "docker"], default=None)
    p_camp.add_argument("--docker-image", default=None)
    p_camp.add_argument("--airgap", action="store_true")
    p_camp.add_argument("--egress-allow", action="append", default=[])
    p_camp.add_argument("--allow-unrestricted-egress", action="store_true")
    p_camp.add_argument("--extra-mount", action="append", default=[])
    p_camp.add_argument("--max-total-wall-s", type=int, default=18000)
    p_camp.add_argument("--max-total-cost", type=float, default=None, help="Global USD ceiling (inherits RILL_MAX_TOTAL_COST / config; 0 = free models only)")
    p_camp.add_argument("--wave-max-wall-s", type=int, default=3600)
    p_camp.add_argument("--wave-max-turns", type=int, default=None)
    p_camp.add_argument("--max-waves", type=int, default=24)
    p_camp.add_argument("--stall-timeout-s", type=int, default=600)
    p_camp.add_argument("--max-subagents", type=int, default=80)
    p_camp.add_argument("--stuck-hard-stop", type=int, default=4)
    p_camp.add_argument("--resume", action="store_true")
    p_camp.add_argument("--profile", choices=["neutral", "objective", "security"], default=None)
    p_camp.add_argument("--goal-tool", action="store_true", default=True)
    p_camp.add_argument("--team-tool", action="store_true")
    p_camp.add_argument("--settlement", action="store_true", default=True)
    p_camp.add_argument("--settlement-max-turns", type=int, default=4)
    p_camp.add_argument("--memory-file", default=None)
    p_camp.add_argument("--no-extensions", action="store_true", help="Disable Skills and declarative Plugins for this campaign")
    p_camp.set_defaults(func=_cmd_campaign)

    # ---- rill models ----
    p_mod = sub.add_parser("models", help="Manage built-in and user-defined LLM endpoints")
    p_mod.add_argument("--workspace", default=None)
    mod_sub = p_mod.add_subparsers(dest="models_cmd", required=True)

    pm_list = mod_sub.add_parser("list", help="List configured models and readiness")
    pm_list.add_argument("--json", action="store_true")

    pm_show = mod_sub.add_parser("show", help="Show details for one model alias")
    pm_show.add_argument("alias")

    pm_add = mod_sub.add_parser("add", help="Add or update a custom OpenAI/Anthropic-compatible model")
    pm_add.add_argument("alias", help="Short alias (e.g., qwen-coder, local-ollama, corp-gw)")
    pm_add.add_argument("--model", required=True, help="Provider model ID (e.g., qwen3-coder-plus)")
    pm_add.add_argument("--api-base", required=True, help="API base URL (e.g., https://.../v1)")
    pm_add.add_argument("--protocol", choices=list(SUPPORTED_PROTOCOLS), default="openai-chat")
    pm_add.add_argument("--api-key-env", default="", help="Env var holding the API key (recommended)")
    pm_add.add_argument("--api-key", default=None, help="Optional API key stored locally in ~/.rill/credentials.json")
    pm_add.add_argument("--input-price", type=float, default=None, help="Optional USD per 1M input tokens (pair with --output-price)")
    pm_add.add_argument("--cached-price", type=float, default=None, help="Optional USD per 1M cached input tokens (defaults to --input-price)")
    pm_add.add_argument("--output-price", type=float, default=None, help="Optional USD per 1M output tokens (pair with --input-price)")
    pm_add.add_argument("--free", action="store_true", help="Explicitly mark model as $0/token free/local model (cost_known=true)")
    pm_add.add_argument("--max-concurrency", type=int, default=3)
    pm_add.add_argument("--effort", default="medium")
    pm_add.add_argument("--description", default="")
    pm_add.add_argument("--set-default", action="store_true")

    pm_rm = mod_sub.add_parser("remove", help="Remove a user-defined model alias")
    pm_rm.add_argument("alias")

    pm_def = mod_sub.add_parser("default", help="Set default model alias")
    pm_def.add_argument("alias")

    pm_test = mod_sub.add_parser("test", help="Test live connectivity for a model alias")
    pm_test.add_argument("alias")
    pm_test.add_argument("--timeout", type=float, default=15.0)
    p_mod.set_defaults(func=_cmd_models)

    # ---- rill config ----
    p_cfg = sub.add_parser("config", help="Inspect/edit unified configuration and workspace trust")
    p_cfg.add_argument("--workspace", default=None)
    cfg_sub = p_cfg.add_subparsers(dest="config_cmd", required=True)
    cfg_sub.add_parser("init", help="Initialize ~/.rill/ starter configuration")
    cfg_sub.add_parser("show", help="Show resolved effective config with per-key provenance")
    pc_set = cfg_sub.add_parser("set", help="Set a user global config key")
    pc_set.add_argument("key")
    pc_set.add_argument("value")
    pc_tr = cfg_sub.add_parser("trust", help="Grant explicit trust for a workspace's .rill/ extensions & config")
    pc_tr.add_argument("--workspace", default=argparse.SUPPRESS)
    pc_tr.add_argument("--scope", action="append", choices=list(TRUST_SCOPES), default=None)
    pc_tr.add_argument("--note", default="")
    pc_untr = cfg_sub.add_parser("untrust", help="Revoke all trust or selected scopes for a workspace")
    pc_untr.add_argument("--workspace", default=argparse.SUPPRESS)
    pc_untr.add_argument("--scope", action="append", choices=list(TRUST_SCOPES), default=None)
    p_cfg.set_defaults(func=_cmd_config)

    # ---- rill memory ----
    p_mem = sub.add_parser("memory", help="Query, supersede, and export revisable exploration memory")
    p_mem.add_argument("--file", default=None, help="Path to memory JSON file (default: $RILL_MEMORY_FILE)")
    mem_sub = p_mem.add_subparsers(dest="mem_cmd", required=True)
    register_memory_subparsers(mem_sub)
    p_mem.set_defaults(func=dispatch_memory)

    # ---- rill skills ----
    p_sk = sub.add_parser("skills", help="List, inspect, install, and toggle SKILL.md extensions")
    p_sk.add_argument("--workspace", default=None)
    sk_sub = p_sk.add_subparsers(dest="skills_cmd", required=True)
    ps_list = sk_sub.add_parser("list", help="List discovered skills with provenance and trust status")
    ps_list.add_argument("--json", action="store_true")
    ps_show = sk_sub.add_parser("show", help="Show skill metadata and SKILL.md body")
    ps_show.add_argument("name")
    ps_en = sk_sub.add_parser("enable", help="Enable a skill")
    ps_en.add_argument("name")
    ps_en.add_argument("--source", default=None, help="Optional source when duplicate names exist (user/workspace/plugin:<name>)")
    ps_en.add_argument("--global", dest="global_scope", action="store_true", help="Apply to all workspaces")
    ps_dis = sk_sub.add_parser("disable", help="Disable a skill")
    ps_dis.add_argument("name")
    ps_dis.add_argument("--source", default=None, help="Optional source when duplicate names exist (user/workspace/plugin:<name>)")
    ps_dis.add_argument("--global", dest="global_scope", action="store_true", help="Apply to all workspaces")
    ps_inst = sk_sub.add_parser("install", help="Install a local skill directory into ~/.rill/skills")
    ps_inst.add_argument("path")
    ps_inst.add_argument("--overwrite", action="store_true")
    ps_rm = sk_sub.add_parser("remove", help="Remove a user-installed skill")
    ps_rm.add_argument("name")
    p_sk.set_defaults(func=_cmd_skills)

    # ---- rill plugins ----
    p_pl = sub.add_parser("plugins", help="List, inspect, install, and toggle declarative plugin packs (v1)")
    p_pl.add_argument("--workspace", default=None)
    pl_sub = p_pl.add_subparsers(dest="plugins_cmd", required=True)
    pp_list = pl_sub.add_parser("list", help="List discovered declarative plugins with trust status")
    pp_list.add_argument("--json", action="store_true")
    pp_show = pl_sub.add_parser("show", help="Show plugin manifest details")
    pp_show.add_argument("name")
    pp_en = pl_sub.add_parser("enable", help="Enable a plugin")
    pp_en.add_argument("name")
    pp_en.add_argument("--source", default=None, help="Optional source when duplicate names exist (user/workspace)")
    pp_en.add_argument("--global", dest="global_scope", action="store_true", help="Apply to all workspaces")
    pp_dis = pl_sub.add_parser("disable", help="Disable a plugin")
    pp_dis.add_argument("name")
    pp_dis.add_argument("--source", default=None, help="Optional source when duplicate names exist (user/workspace)")
    pp_dis.add_argument("--global", dest="global_scope", action="store_true", help="Apply to all workspaces")
    pp_inst = pl_sub.add_parser("install", help="Install a local declarative plugin directory into ~/.rill/plugins")
    pp_inst.add_argument("path")
    pp_inst.add_argument("--overwrite", action="store_true")
    pp_rm = pl_sub.add_parser("remove", help="Remove a user-installed plugin")
    pp_rm.add_argument("name")
    p_pl.set_defaults(func=_cmd_plugins)

    # ---- rill doctor ----
    p_doc = sub.add_parser("doctor", help="Diagnose environment, Docker, models, trust, and optional extras")
    p_doc.add_argument("--workspace", default=None)
    p_doc.add_argument("--json", action="store_true")
    p_doc.set_defaults(func=_cmd_doctor)

    # ---- rill report ----
    p_rep = sub.add_parser("report", help="Offline read-only 3-state verification of saved run/campaign results")
    p_rep.add_argument("summary_path")
    p_rep.add_argument("--workspace", default=None)
    p_rep.add_argument("--journal", default=None)
    p_rep.add_argument("--metrics", default=None)
    p_rep.add_argument("--require-file", action="append", default=[])
    p_rep.add_argument("--require-json", action="append", default=[])
    p_rep.add_argument("--sha256", action="append", nargs=2, default=[], metavar=("PATH", "HEX"))
    p_rep.set_defaults(func=_cmd_report)

    # ---- rill tasks ----
    p_tsk = sub.add_parser("tasks", help="Inspect, stream events, approve goals, steer teams, and stop tasks")
    tsk_sub = p_tsk.add_subparsers(dest="tasks_cmd", required=True)

    pt_list = tsk_sub.add_parser("list", help="List tracked tasks and lifecycle status")
    pt_list.add_argument("--status", default=None)
    pt_list.add_argument("--limit", type=int, default=30)
    pt_list.add_argument("--json", action="store_true")

    pt_show = tsk_sub.add_parser("show", help="Show full task snapshot (lifecycle, goal, events, graph summary)")
    pt_show.add_argument("task_id")

    pt_ev = tsk_sub.add_parser("events", help="Read structured events.jsonl (or SSE frames) for a task")
    pt_ev.add_argument("task_id")
    pt_ev.add_argument("--since", type=int, default=0, help="Only events with seq > N")
    pt_ev.add_argument("--type", action="append", default=None, help="Filter by event type (repeatable)")
    pt_ev.add_argument("--limit", type=int, default=None)
    pt_ev.add_argument("--sse", action="store_true", help="Format output as Server-Sent Events frames")

    pt_gr = tsk_sub.add_parser("graph", help="Export Exploration + Code Asset Dual-Graph JSON for a task")
    pt_gr.add_argument("task_id")

    pt_go = tsk_sub.add_parser("goal", help="Inspect, revise, or approve/reject proposed goal revisions")
    pt_go.add_argument("task_id")
    pt_go.add_argument("--proposal-id", help="ID from the pending proposed_revision")
    decision = pt_go.add_mutually_exclusive_group()
    decision.add_argument("--approve", action="store_true")
    decision.add_argument("--reject", action="store_true")
    decision.add_argument("--revise", default=None, help="New authoritative user objective text")
    pt_go.add_argument("--note", default="")

    pt_st = tsk_sub.add_parser("steer", help="Send a live steer directive to a team member")
    pt_st.add_argument("task_id")
    pt_st.add_argument("member")
    pt_st.add_argument("message")

    tsk_sub.add_parser("recover", help="Recover queued automations and pause interrupted workers")
    for command in ("pause", "resume"):
        control = tsk_sub.add_parser(command, help=f"{command.title()} a Workbench automation")
        control.add_argument("task_id")
    pt_sp = tsk_sub.add_parser("stop", help="Stop a running or paused task cleanly")
    pt_sp.add_argument("task_id")
    pt_sp.add_argument("--reason", default="user_requested")
    p_tsk.set_defaults(func=_cmd_tasks)

    # ---- rill ui ----
    p_ui = sub.add_parser("ui", help="Launch local Rill Workbench HTTP/SSE server (optional [ui] extra)")
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1; non-loopback requires --token)")
    p_ui.add_argument("--port", type=int, default=8787)
    p_ui.add_argument("--token", default=None, help="Optional auth token (also reads RILL_UI_TOKEN)")
    p_ui.add_argument("--static-dir", default=None, help="Optional built frontend dist directory to mount at /")
    p_ui.add_argument("--log-level", default="info", choices=["critical", "error", "warning", "info", "debug"])
    p_ui.set_defaults(func=_cmd_ui)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
