"""User-facing CLI entry point for Rill (`rill run|campaign|models|config|memory|report|doctor|ui`)."""
from __future__ import annotations

import argparse
import json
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
    workdir = Path(args.workdir)
    cfg = resolve_config(workspace=workdir)["values"]
    profile_name = args.profile or str(cfg.get("profile") or "security")
    mode = args.mode or str(cfg.get("mode") or "audit")
    default_model = str(cfg.get("default_model") or "deepseek")
    provider_preset = args.provider or (None if args.model else default_model)
    sandbox = args.sandbox or str(cfg.get("sandbox") or "local")
    docker_image = args.docker_image or str(cfg.get("docker_image") or "rill-sandbox:latest")
    airgap = bool(args.airgap or cfg.get("airgap"))
    raw_turns = args.max_turns if args.max_turns is not None else cfg.get("max_turns")
    max_turns = int(raw_turns) if raw_turns is not None else 30
    max_cost = _resolve_budget_cap(args.max_total_cost, cfg, fallback=0.40)

    feat, _ = resolve_profile(
        profile_name,
        mode=mode,
        enable_subagent=args.subagent,
        max_subagents=args.max_subagents,
        max_total_cost_usd=max_cost,
    )
    if args.cognitive_state:
        feat.cognitive_state = True
    if args.coverage_ledger:
        feat.coverage_ledger = True
    if args.stuck_guard:
        feat.stuck_guard = True
    if args.verifier:
        feat.verifier = True
    if args.tier_router:
        feat.tier_router = True
    if args.surface_map:
        feat.surface_map = True
    if args.context_pruner:
        feat.context_pruner = True

    spec = RunSpec(
        task=args.task,
        workdir=workdir,
        session_dir=Path(args.session_dir) if args.session_dir else None,
        mode=mode,
        provider_preset=provider_preset,
        model=args.model,
        reasoning_effort=args.effort or str(cfg.get("effort") or "medium"),
        max_turns=max_turns,
        max_wall_s=args.max_wall_s,
        max_cost_usd=max_cost,
        sandbox=sandbox,
        docker_image=docker_image,
        docker_egress_allowlist=(args.egress_allow if (airgap or args.egress_allow) else None),
        extra_mounts=args.extra_mount or [],
        shell=args.shell,
        features=feat,
        enable_goal_tool=bool(args.goal_tool if args.goal_tool is not None else cfg.get("goal_tool", True)),
        enable_team_tool=bool(args.team_tool if args.team_tool is not None else cfg.get("team_tool", False)),
        settlement_enabled=bool(args.settlement if args.settlement is not None else cfg.get("settlement", True)),
        settlement_max_turns=args.settlement_max_turns,
        memory_path=Path(args.memory_file) if args.memory_file else None,
        profile=profile_name,
    )
    try:
        res = run_agent(spec)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({k: v for k, v in res.items() if k != "reply"}, indent=2, ensure_ascii=False))
    if res.get("reply"):
        print("\n--- FINAL REPLY ---\n")
        print(res["reply"])
    return int(res.get("exit_code") or 0)


def _cmd_campaign(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir)
    cfg_bundle = resolve_config(workspace=workdir)
    cfg_vals = cfg_bundle["values"]
    cfg_sources = cfg_bundle["sources"]
    profile_name = args.profile or str(cfg_vals.get("profile") or "security")
    airgap = False if args.allow_unrestricted_egress else bool(args.airgap or args.egress_allow or cfg_vals.get("airgap"))
    default_model = str(cfg_vals.get("default_model") or "deepseek")
    provider_preset = args.provider or (None if args.model else default_model)
    # Follow unified budget config when set by user/workspace/env; otherwise use campaign default ($2.50)
    if args.max_total_cost is not None:
        max_cost = _resolve_budget_cap(args.max_total_cost, cfg_vals, fallback=2.50)
    elif cfg_sources.get("max_total_cost_usd") != "default":
        max_cost = _resolve_budget_cap(None, cfg_vals, fallback=2.50)
    else:
        max_cost = 2.50

    cfg = CampaignConfig(
        task=args.task,
        workdir=workdir,
        campaign_dir=Path(args.out_dir),
        mode=args.mode or str(cfg_vals.get("mode") or "audit"),
        provider_preset=provider_preset,
        model=args.model,
        reasoning_effort=args.effort or str(cfg_vals.get("effort") or "medium"),
        sandbox=args.sandbox or "docker",
        docker_image=args.docker_image or str(cfg_vals.get("docker_image") or "rill-sandbox:latest"),
        docker_egress_allowlist=(list(args.egress_allow or []) if airgap else None),
        extra_mounts=args.extra_mount or [],
        max_total_wall_s=args.max_total_wall_s,
        max_total_cost_usd=max_cost,
        wave_max_wall_s=args.wave_max_wall_s,
        wave_max_turns=(args.wave_max_turns if (args.wave_max_turns and args.wave_max_turns > 0) else None),
        max_waves=args.max_waves,
        stall_timeout_s=args.stall_timeout_s,
        max_subagents_total=args.max_subagents,
        stuck_hard_stop_nudges=args.stuck_hard_stop,
        resume=args.resume,
        enable_goal_tool=args.goal_tool,
        enable_team_tool=args.team_tool,
        settlement_enabled=args.settlement,
        settlement_max_turns=args.settlement_max_turns,
        profile=profile_name,
        memory_path=Path(args.memory_file) if args.memory_file else None,
    )
    try:
        summary = run_campaign(cfg)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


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
        existed = TrustStore().revoke(ws)
        print(json.dumps({"ok": True, "revoked": existed, "workspace": str(ws.resolve())}, indent=2, ensure_ascii=False))
        return 0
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
        import uvicorn  # noqa: F401
    except ImportError:
        print(
            "Rill Workbench UI dependencies are optional and not installed.\n"
            'Install them with: pip install "rill-agent[ui]"  (or pip install -e ".[ui]")',
            file=sys.stderr,
        )
        return 2
    print(
        f"Rill Workbench UI endpoint reserved at http://{args.host}:{args.port} "
        "(application service & Workbench frontend land in PR #3/#4)."
    )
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
    p_run.set_defaults(func=_cmd_run)

    # ---- rill campaign ----
    p_camp = sub.add_parser("campaign", help="Run a long-horizon multi-wave campaign with Watchdog and --resume")
    p_camp.add_argument("--task", required=True, help="Mission prompt")
    p_camp.add_argument("--workdir", default=".")
    p_camp.add_argument("--out-dir", default="runs/campaign_latest")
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
    pc_tr.add_argument("--scope", action="append", choices=list(TRUST_SCOPES), default=None)
    pc_tr.add_argument("--note", default="")
    cfg_sub.add_parser("untrust", help="Revoke trust for a workspace")
    p_cfg.set_defaults(func=_cmd_config)

    # ---- rill memory ----
    p_mem = sub.add_parser("memory", help="Query, supersede, and export revisable exploration memory")
    p_mem.add_argument("--file", default=None, help="Path to memory JSON file (default: $RILL_MEMORY_FILE)")
    mem_sub = p_mem.add_subparsers(dest="mem_cmd", required=True)
    register_memory_subparsers(mem_sub)
    p_mem.set_defaults(func=dispatch_memory)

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

    # ---- rill ui (reserved entry point) ----
    p_ui = sub.add_parser("ui", help="Launch local Rill Workbench web console (optional [ui] extra)")
    p_ui.add_argument("--host", default="127.0.0.1")
    p_ui.add_argument("--port", type=int, default=8787)
    p_ui.set_defaults(func=_cmd_ui)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
