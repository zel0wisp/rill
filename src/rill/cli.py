"""User-facing CLI entry point for Rill (`rill run|campaign|models|config|memory|report|doctor|ui`)."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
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


def _format_worker_status(st: dict[str, Any]) -> str:
    lines = [
        f"状态: {st.get('state')}  在线: {'是' if st.get('online') else '否'}",
        f"Worker ID: {st.get('worker_id') or '-'}  PID: {st.get('pid') or '-'}",
        f"最近心跳: {st.get('heartbeat_at') or '-'} (距今 {st.get('heartbeat_age_s')}s, 超时阈值 {st.get('stale_after_s')}s)",
        f"运行中任务: {st.get('active_count')} / 最大并发: {st.get('max_concurrent_tasks')}  "
        f"(同一工作区最多 {st.get('max_concurrent_tasks_per_workspace')})",
        f"队列中等待: {st.get('queue_length')}",
        f"自动恢复: {'开启' if st.get('auto_recover') else '关闭'}  最大重试: {st.get('max_retries')}",
        f"主目录: {st.get('home')}",
        f"日志: {st.get('log_path')}",
    ]
    budget = st.get("budget")
    if isinstance(budget, dict):
        lines.append(
            "今日费用: " + (f"${budget.get('day', {}).get('settled_usd', 0):.4f}" if isinstance(budget.get("day"), dict) else "-")
            + "  本月费用: " + (f"${budget.get('month', {}).get('settled_usd', 0):.4f}" if isinstance(budget.get("month"), dict) else "-")
            + f"  时区: {budget.get('timezone')}"
        )
    auto = st.get("autostart")
    if isinstance(auto, dict):
        lines.append(f"开机自启: {'已启用' if auto.get('enabled') else '未启用'} ({auto.get('platform') or '-'})")
    for item in st.get("active_tasks") or []:
        lines.append(f"  - {item.get('task_id')} pid={item.get('pid')} 已运行 {item.get('elapsed_s')}s 工作区={item.get('workspace')}")
    return "\n".join(lines)


def _worker_patch_from_args(args: argparse.Namespace) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    if getattr(args, "max_concurrent", None) is not None:
        patch["max_concurrent_tasks"] = args.max_concurrent
    if getattr(args, "max_per_workspace", None) is not None:
        patch["max_concurrent_tasks_per_workspace"] = args.max_per_workspace
    if getattr(args, "max_retries", None) is not None:
        patch["max_retries"] = args.max_retries
    auto = getattr(args, "auto_recover", None)
    if auto is not None:
        patch["auto_recover"] = auto == "on"
    return patch


def _cmd_worker(args: argparse.Namespace) -> int:
    from rill.config.settings import get_rill_home
    from rill.service import daemon as worker_daemon
    from rill.service.worker_config import load_worker_config, update_worker_config

    home = get_rill_home()
    action = args.worker_cmd
    if action == "autostart":
        return _cmd_worker_autostart(args)
    try:
        if action in ("start", "restart"):
            patch = _worker_patch_from_args(args)
            if patch:
                update_worker_config(home, {"worker": patch})
            cfg = load_worker_config(home)
            if action == "start":
                res = worker_daemon.start_worker(home, config=cfg, foreground=bool(getattr(args, "foreground", False)))
            else:
                res = worker_daemon.restart_worker(home, config=cfg)
            if getattr(args, "json", False):
                print(json.dumps(res, indent=2, ensure_ascii=False))
            elif res.get("ok"):
                st = res.get("status") or (res.get("start") or {}).get("status") or {}
                if res.get("already_running"):
                    print("常驻 Worker 已在运行。")
                elif res.get("foreground"):
                    print("常驻 Worker 前台进程已退出。")
                else:
                    print("常驻 Worker 已启动。")
                if isinstance(st, dict) and st:
                    print(_format_worker_status(st))
                elif res.get("dry_run"):
                    print(" ".join(res.get("command") or []))
            else:
                print(f"启动失败: {res.get('error')}", file=sys.stderr)
                tail = res.get("log_tail")
                if tail:
                    print(tail, file=sys.stderr)
                return 1
            return 0
        if action == "stop":
            res = worker_daemon.stop_worker(home, timeout_s=getattr(args, "timeout", None), force=bool(getattr(args, "force", False)))
            if getattr(args, "json", False):
                print(json.dumps(res, indent=2, ensure_ascii=False))
            elif not res.get("stopped"):
                print("常驻 Worker 未在运行。")
            elif res.get("forced"):
                print("常驻 Worker 已强制停止。")
            else:
                print("常驻 Worker 已优雅停止。")
            return 0
        if action == "status":
            st = worker_daemon.worker_status(home)
            if getattr(args, "json", False):
                print(json.dumps(st, indent=2, ensure_ascii=False))
            else:
                print(_format_worker_status(st))
            return 0 if st.get("online") else 1
        if action == "logs":
            lines = worker_daemon.read_worker_log(home, lines=int(getattr(args, "lines", 100)))
            if getattr(args, "json", False):
                print(json.dumps({"count": len(lines), "lines": lines}, indent=2, ensure_ascii=False))
            else:
                print("\n".join(lines) if lines else "暂无 Worker 日志。")
            return 0
        if action == "config":
            cfg = load_worker_config(home)
            if getattr(args, "set", None):
                patch = {}
                for item in args.set:
                    if "=" not in item:
                        raise ValueError(f"无效设置 {item!r}，格式为 worker.key=value 或 budget.key=value")
                    dotted, raw = item.split("=", 1)
                    section, _, key = dotted.partition(".")
                    if not key:
                        raise ValueError(f"无效设置 {item!r}")
                    value: Any = raw
                    low = raw.strip().lower()
                    if low in ("true", "false"):
                        value = low == "true"
                    elif low in ("null", "none", ""):
                        value = None
                    else:
                        try:
                            value = int(raw) if raw.strip().lstrip("-").isdigit() else float(raw)
                        except ValueError:
                            value = raw
                    patch.setdefault(section, {})[key] = value
                cfg = update_worker_config(home, patch)
            print(json.dumps(cfg, indent=2, ensure_ascii=False))
            return 0
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 1


def _schedule_payload_from_args(args: argparse.Namespace, *, creating: bool) -> dict[str, Any]:
    from rill.service.scheduler import normalize_weekdays, parse_duration

    data: dict[str, Any] = {}
    direct = {
        "task": "task", "workdir": "workdir", "title": "title", "provider": "provider", "model": "model",
        "effort": "effort", "sandbox": "sandbox", "docker_image": "docker_image", "profile": "profile",
        "deliverable": "deliverable", "acceptance": "acceptance", "timezone": "timezone",
        "misfire_policy": "misfire_policy",
    }
    for attr, key in direct.items():
        val = getattr(args, attr, None)
        if val is not None:
            data[key] = val
    if getattr(args, "airgap", False):
        data["airgap"] = True
    if getattr(args, "per_run_cost", None) is not None:
        data["per_run_cost_usd"] = float(args.per_run_cost)
    if getattr(args, "total_budget", None) is not None:
        data["total_budget_usd"] = float(args.total_budget)
    if getattr(args, "max_waves", None) is not None:
        data["max_waves"] = int(args.max_waves)
    if getattr(args, "max_wall_s", None) is not None:
        data["max_wall_s"] = int(args.max_wall_s)
    if getattr(args, "wave_max_wall_s", None) is not None:
        data["wave_max_wall_s"] = int(args.wave_max_wall_s)
    if getattr(args, "delivery_checks", None) is not None:
        import json as _json

        try:
            data["delivery_checks"] = _json.loads(args.delivery_checks)
        except ValueError as exc:
            raise ValueError(f"--delivery-checks 不是有效 JSON：{exc}") from exc
    # Trigger selection: explicit --kind, else infer from whichever trigger flag was given.
    kind = getattr(args, "kind", None)
    trigger_flags = {
        "once": getattr(args, "at", None) is not None,
        "interval": getattr(args, "every", None) is not None,
        "daily": getattr(args, "daily", False),
        "weekly": getattr(args, "weekly", False),
        "cron": getattr(args, "cron", None) is not None,
    }
    chosen = [k for k, v in trigger_flags.items() if v]
    if kind is None:
        if len(chosen) == 1:
            kind = chosen[0]
        elif not chosen:
            kind = None if not creating else ""
    if kind:
        data["kind"] = kind
    if getattr(args, "at", None) is not None:
        data["at"] = args.at
    if getattr(args, "every", None) is not None:
        data["every_s"] = parse_duration(args.every)
    if getattr(args, "daily", False) or getattr(args, "weekly", False):
        data["kind"] = "weekly" if getattr(args, "weekly", False) else "daily"
        data["time"] = args.time or data.get("time")
    elif getattr(args, "time", None) is not None:
        data["time"] = args.time
    if getattr(args, "weekdays", None) is not None:
        data["weekdays"] = normalize_weekdays(args.weekdays)
        if creating and "kind" not in data:
            data["kind"] = "weekly"
    if getattr(args, "cron", None) is not None:
        data["cron"] = args.cron
    return data


def _cmd_schedules(args: argparse.Namespace) -> int:
    from rill.config.settings import get_rill_home
    from rill.service.scheduler import Scheduler, ScheduleStore

    home = get_rill_home()
    store = ScheduleStore(home)
    action = args.schedules_cmd
    try:
        if action == "list":
            rows = [Scheduler(home, store=store).details(s["schedule_id"]) for s in store.list_schedules()]
            if args.json:
                print(json.dumps({"count": len(rows), "schedules": rows}, indent=2, ensure_ascii=False))
            else:
                if not rows:
                    print("暂无定时任务。")
                for r in rows:
                    state = "启用" if r.get("enabled") else "禁用"
                    nxt = r.get("next_run_at")
                    nxt_s = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(nxt)) if isinstance(nxt, (int, float)) else "-"
                    print(f"{r['schedule_id']:16s} {state:4s} {r['kind']:8s} 下次={nxt_s} "
                          f"已用=${r.get('spent_usd', 0):.4f} {r.get('title', '')}")
            return 0
        if action == "create":
            data = _schedule_payload_from_args(args, creating=True)
            sched = store.create(data)
            if args.json:
                print(json.dumps(sched, indent=2, ensure_ascii=False))
            else:
                print(f"已创建定时任务 {sched['schedule_id']}：{sched['title']}")
            return 0
        if action == "show":
            detail = Scheduler(home, store=store).details(args.schedule_id)
            if args.json:
                print(json.dumps(detail, indent=2, ensure_ascii=False))
            else:
                print(f"计划: {detail['schedule_id']}  {detail['title']}")
                print(f"类型: {detail['kind']}  时区: {detail['timezone']}  启用: {detail['enabled']}")
                print(f"目标: {detail['task']}")
                print(f"工作区: {detail['workdir']}")
                print(f"单次预算: ${detail['per_run_cost_usd']}  累计已用: ${detail['spent_usd']:.4f}  "
                      f"累计上限: {detail['total_budget_usd'] if detail['total_budget_usd'] is not None else '不限制'}")
                print(f"下次触发: {detail['next_run_at']}  历史执行: {detail['runs_count']}")
                for run in detail["runs"][-10:]:
                    print(f"  {run.get('run_id')} {run.get('status'):18s} slot={run.get('scheduled_for')} "
                          f"task={run.get('task_id') or '-'} cost=${run.get('cost_usd', 0):.4f} {run.get('reason') or ''}")
            return 0
        if action == "update":
            patch = _schedule_payload_from_args(args, creating=False)
            if not patch:
                raise ValueError("没有需要更新的字段。")
            sched = store.update(args.schedule_id, patch)
            print(json.dumps(sched if args.json else {"ok": True, "schedule_id": sched["schedule_id"]},
                             indent=2, ensure_ascii=False))
            return 0
        if action == "enable":
            store.set_enabled(args.schedule_id, True)
            print(json.dumps({"ok": True, "schedule_id": args.schedule_id, "enabled": True}))
            return 0
        if action == "disable":
            store.set_enabled(args.schedule_id, False)
            print(json.dumps({"ok": True, "schedule_id": args.schedule_id, "enabled": False}))
            return 0
        if action == "remove":
            existed = store.delete(args.schedule_id)
            print(json.dumps({"ok": existed, "schedule_id": args.schedule_id, "removed": existed}))
            return 0 if existed else 1
        if action == "run":
            run = Scheduler(home, store=store).manual_run(args.schedule_id, force=bool(args.force))
            print(json.dumps(run, indent=2, ensure_ascii=False))
            return 0
    except (KeyError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 1


def _cmd_worker_autostart(args: argparse.Namespace) -> int:
    from rill.config.settings import get_rill_home
    from rill.service.autostart import autostart_status, disable_autostart, enable_autostart

    home = get_rill_home()
    action = args.autostart_cmd
    try:
        if action == "status":
            st = autostart_status(home)
            if args.json:
                print(json.dumps(st, indent=2, ensure_ascii=False))
            else:
                print(f"平台: {st['platform']}  方式: {st.get('method') or '-'}")
                print(f"已注册: {'是' if st.get('installed') else '否'}  已启用: {'是' if st.get('enabled') else '否'}")
                print(f"目标: {st.get('target') or '-'}")
            return 0
        if action == "enable":
            res = enable_autostart(home, dry_run=bool(args.dry_run))
            if args.json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                print(("计划（未执行）" if res.get("dry_run") else "已启用") + f"开机自启：{res['target']}")
                if res.get("dry_run"):
                    print(" ".join(res["commands"][0]) if res.get("commands") else "")
            return 0 if res.get("dry_run") or res.get("ok") else 1
        if action == "disable":
            res = disable_autostart(home, dry_run=bool(args.dry_run))
            if args.json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                print(("计划（未执行）" if res.get("dry_run") else "已关闭") + "开机自启。")
            return 0
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 1


def _cmd_budget(args: argparse.Namespace) -> int:
    from rill.config.settings import get_rill_home
    from rill.core.budget import GlobalBudgetLedger
    from rill.service.worker_config import load_worker_config, update_worker_config

    home = get_rill_home()
    action = args.budget_cmd
    try:
        if action == "status":
            summary = GlobalBudgetLedger.from_home(home).summary()
            if getattr(args, "json", False):
                print(json.dumps(summary, indent=2, ensure_ascii=False))
            else:
                day, month = summary["day"], summary["month"]
                print(f"时区: {summary['timezone']}  今日: {summary['day_key']}  本月: {summary['month_key']}")
                print(f"今日已消费: ${day['settled_usd']:.6f}  预留: ${day['reserved_usd']:.6f}  "
                      f"上限: {('$%.4f' % day['limit_usd']) if day['limit_usd'] is not None else '不限制'}  "
                      f"剩余: {('$%.4f' % day['remaining_usd']) if day['remaining_usd'] is not None else '-'}")
                print(f"本月已消费: ${month['settled_usd']:.6f}  上限: "
                      f"{('$%.4f' % month['limit_usd']) if month['limit_usd'] is not None else '不限制'}  "
                      f"剩余: {('$%.4f' % month['remaining_usd']) if month['remaining_usd'] is not None else '-'}")
                print(f"未知价格调用（今日）: {day['unknown_pricing_calls']}  策略: {summary['unknown_pricing_policy']}")
                if summary.get("exhausted"):
                    print(f"预算状态: 已耗尽 ({summary.get('exhausted_reason')})")
            return 0
        if action == "set":
            patch: dict[str, Any] = {}
            cfg = load_worker_config(home)
            if getattr(args, "daily", None) is not None:
                patch["daily_limit_usd"] = None if str(args.daily).lower() in ("none", "null", "off") else float(args.daily)
            if getattr(args, "monthly", None) is not None:
                patch["monthly_limit_usd"] = None if str(args.monthly).lower() in ("none", "null", "off") else float(args.monthly)
            if getattr(args, "timezone", None) is not None:
                patch["timezone"] = args.timezone
            if getattr(args, "unknown_pricing", None) is not None:
                patch["unknown_pricing_policy"] = args.unknown_pricing
            if not patch:
                raise ValueError("请提供 --daily、--monthly、--timezone 或 --unknown-pricing。")
            updated = update_worker_config(home, {"budget": patch}, base=cfg)
            print(json.dumps(updated["budget"], indent=2, ensure_ascii=False))
            return 0
        if action == "entries":
            rows = GlobalBudgetLedger.from_home(home).entries(limit=int(args.limit), day=args.day)
            if getattr(args, "json", False):
                print(json.dumps({"count": len(rows), "entries": rows}, indent=2, ensure_ascii=False))
            else:
                for e in rows:
                    amount = f"${e['actual_usd']:.6f}" if e.get("cost_known") else "未知价格"
                    print(f"{e.get('day')} {e.get('task_id') or '-':18s} {e.get('category') or '-':10s} "
                          f"{amount:12s} {e.get('model') or '-'} {e.get('note') or ''}")
            return 0
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 1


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
    AutomationQueue(RillService()).recover(automatic=True)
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

    # ---- rill schedules ----
    p_sch = sub.add_parser("schedules", help="Create and manage scheduled automation tasks (cron/daily/weekly/interval/once)")
    sch_sub = p_sch.add_subparsers(dest="schedules_cmd", required=True)
    ps_list = sch_sub.add_parser("list", help="List schedules with next run and spent budget")
    ps_list.add_argument("--json", action="store_true")

    def _add_schedule_fields(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--task", default=None)
        sp.add_argument("--workdir", default=None)
        sp.add_argument("--title", default=None)
        sp.add_argument("--kind", choices=["once", "interval", "daily", "weekly", "cron"], default=None)
        sp.add_argument("--at", default=None, help="ISO-8601 timestamp or epoch seconds (kind=once)")
        sp.add_argument("--every", default=None, help="Interval duration, e.g. 30s, 5m, 2h (kind=interval)")
        sp.add_argument("--daily", action="store_true", help="Run every day at --time")
        sp.add_argument("--weekly", action="store_true", help="Run on --weekdays at --time")
        sp.add_argument("--time", default=None, help="HH:MM local time for daily/weekly")
        sp.add_argument("--weekdays", default=None, help="Comma list: 0-6 (0=Monday) or mon,tue,...")
        sp.add_argument("--cron", default=None, help="5-field cron expression: 'min hour dom month dow'")
        sp.add_argument("--timezone", default=None, help="IANA timezone (default: budget.timezone)")
        sp.add_argument("--per-run-cost", type=float, default=None, help="Budget for each run in USD (required)")
        sp.add_argument("--total-budget", type=float, default=None, help="Cumulative schedule budget in USD")
        sp.add_argument("--misfire-policy", choices=["skip", "run_once"], default=None)
        sp.add_argument("--profile", choices=["neutral", "objective", "security"], default=None)
        sp.add_argument("--provider", default=None)
        sp.add_argument("--model", default=None)
        sp.add_argument("--effort", default=None)
        sp.add_argument("--sandbox", choices=["local", "docker"], default=None)
        sp.add_argument("--docker-image", default=None)
        sp.add_argument("--airgap", action="store_true")
        sp.add_argument("--max-waves", type=int, default=None)
        sp.add_argument("--max-wall-s", type=int, default=None)
        sp.add_argument("--wave-max-wall-s", type=int, default=None)
        sp.add_argument("--acceptance", choices=["human_review", "file_nonempty", "json_valid"], default=None)
        sp.add_argument("--deliverable", default=None)
        sp.add_argument("--delivery-checks", default=None, help="JSON list of delivery checks")

    ps_create = sch_sub.add_parser("create", help="Create a schedule")
    _add_schedule_fields(ps_create)
    ps_create.add_argument("--json", action="store_true")
    ps_show = sch_sub.add_parser("show", help="Show a schedule, next run, budget and recent runs")
    ps_show.add_argument("schedule_id")
    ps_show.add_argument("--json", action="store_true")
    ps_update = sch_sub.add_parser("update", help="Update schedule fields (existing task instances stay unchanged)")
    ps_update.add_argument("schedule_id")
    _add_schedule_fields(ps_update)
    ps_update.add_argument("--json", action="store_true")
    for name in ("enable", "disable", "remove"):
        sp_ = sch_sub.add_parser(name, help=f"{name.title()} a schedule")
        sp_.add_argument("schedule_id")
    ps_run = sch_sub.add_parser("run", help="Run a schedule immediately")
    ps_run.add_argument("schedule_id")
    ps_run.add_argument("--force", action="store_true", help="Ignore cumulative/global budget guards")
    p_sch.set_defaults(func=_cmd_schedules)

    # ---- rill budget ----
    p_bud = sub.add_parser("budget", help="Inspect and configure the global daily/monthly budget ledger")
    bud_sub = p_bud.add_subparsers(dest="budget_cmd", required=True)
    pb_status = bud_sub.add_parser("status", help="Show today's and this month's spend, limits and remaining budget")
    pb_status.add_argument("--json", action="store_true")
    pb_set = bud_sub.add_parser("set", help="Set global limits (null/none disables a limit)")
    pb_set.add_argument("--daily", default=None, help="Daily limit in USD, or none")
    pb_set.add_argument("--monthly", default=None, help="Monthly limit in USD, or none")
    pb_set.add_argument("--timezone", default=None, help="IANA timezone for period boundaries (e.g. Asia/Shanghai)")
    pb_set.add_argument("--unknown-pricing", choices=["block", "allow"], default=None)
    pb_ent = bud_sub.add_parser("entries", help="List recent global budget entries")
    pb_ent.add_argument("--limit", type=int, default=50)
    pb_ent.add_argument("--day", default=None, help="Filter by local day key YYYY-MM-DD")
    pb_ent.add_argument("--json", action="store_true")
    p_bud.set_defaults(func=_cmd_budget)

    # ---- rill worker ----
    p_wrk = sub.add_parser("worker", help="Manage the resident background worker daemon and its queue")
    wrk_sub = p_wrk.add_subparsers(dest="worker_cmd", required=True)
    for name in ("start", "restart"):
        pw = wrk_sub.add_parser(name, help=f"{name.title()} the resident worker (detached unless --foreground)")
        pw.add_argument("--foreground", action="store_true", help="Run in the current process (start only)")
        pw.add_argument("--max-concurrent", type=int, default=None, help="Persist worker.max_concurrent_tasks")
        pw.add_argument("--max-per-workspace", type=int, default=None, help="Persist worker.max_concurrent_tasks_per_workspace")
        pw.add_argument("--max-retries", type=int, default=None, help="Persist worker.max_retries")
        pw.add_argument("--auto-recover", choices=["on", "off"], default=None, help="Persist worker.auto_recover")
        pw.add_argument("--json", action="store_true")
    pw_stop = wrk_sub.add_parser("stop", help="Gracefully stop the resident worker (waits for active tasks)")
    pw_stop.add_argument("--force", action="store_true", help="Terminate the daemon immediately (children keep running)")
    pw_stop.add_argument("--timeout", type=float, default=None, help="Seconds to wait before forcing")
    pw_stop.add_argument("--json", action="store_true")
    pw_status = wrk_sub.add_parser("status", help="Show resident worker status, queue and budget")
    pw_status.add_argument("--json", action="store_true")
    pw_logs = wrk_sub.add_parser("logs", help="Show the tail of the resident worker log")
    pw_logs.add_argument("-n", "--lines", type=int, default=100)
    pw_logs.add_argument("--json", action="store_true")
    pw_cfg = wrk_sub.add_parser("config", help="Show or update worker/budget settings in <RILL_HOME>/worker.json")
    pw_cfg.add_argument("--set", action="append", default=[], metavar="SECTION.KEY=VALUE")
    pw_auto = wrk_sub.add_parser("autostart", help="Opt-in per-user autostart registration for the resident worker")
    auto_sub = pw_auto.add_subparsers(dest="autostart_cmd", required=True)
    pa_status = auto_sub.add_parser("status", help="Show autostart registration status")
    pa_status.add_argument("--json", action="store_true")
    for name in ("enable", "disable"):
        pa = auto_sub.add_parser(name, help=f"{name.title()} autostart registration (user-level, no admin)")
        pa.add_argument("--dry-run", action="store_true", help="Show planned files/commands without changing the system")
        pa.add_argument("--json", action="store_true")
    p_wrk.set_defaults(func=_cmd_worker)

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
