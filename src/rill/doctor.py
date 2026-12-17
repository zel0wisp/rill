"""Environment and configuration diagnostics (`rill doctor`)."""
from __future__ import annotations

import importlib.util
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from rill._version import __version__
from rill.config.models import ModelRegistry
from rill.config.settings import resolve_config
from rill.extensions.plugins import PluginRegistry
from rill.extensions.skills import SkillRegistry
from rill.runtime.win_shell import resolve_shell


def _cmd_version(cmd: list[str], timeout_s: float = 5.0) -> tuple[bool, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
        out = (r.stdout or r.stderr or "").strip().splitlines()
        return r.returncode == 0, (out[0] if out else "")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)


def _has_module(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def run_doctor(*, workspace: Path | None = None, home: Path | None = None) -> dict[str, Any]:
    """Inspect runtime prerequisites, configured models, trust state, and optional extras."""
    cfg_bundle = resolve_config(workspace=workspace, home=home)
    cfg = cfg_bundle["values"]
    registry = ModelRegistry(home=home, workspace=workspace)
    models = registry.list_models(include_untrusted_workspace=True)
    default_alias = registry.get_default_alias()

    checks: list[dict[str, Any]] = []

    py_ok = sys.version_info >= (3, 10)
    checks.append({
        "name": "python",
        "ok": py_ok,
        "detail": f"{platform.python_version()} ({platform.system()} {platform.machine()})",
    })

    try:
        shell_argv, shell_kind = resolve_shell()
        checks.append({"name": "shell", "ok": True, "detail": f"{shell_kind}: {' '.join(shell_argv)}"})
    except Exception as exc:
        checks.append({"name": "shell", "ok": False, "detail": str(exc)})

    git_ok, git_ver = _cmd_version(["git", "--version"])
    checks.append({"name": "git", "ok": git_ok, "detail": git_ver or "not found"})

    rg_path = shutil.which("rg")
    checks.append({"name": "ripgrep", "ok": bool(rg_path), "detail": rg_path or "optional (not on PATH)"})

    docker_ok, docker_ver = _cmd_version(["docker", "info", "--format", "{{.ServerVersion}}"], timeout_s=6.0)
    img_ok = False
    docker_img = str(cfg.get("docker_image") or "rill-sandbox:latest")
    if docker_ok:
        img_ok, _ = _cmd_version(["docker", "image", "inspect", docker_img], timeout_s=5.0)
    checks.append({
        "name": "docker",
        "ok": docker_ok,
        "detail": (
            f"daemon {docker_ver}; image {docker_img}={'present' if img_ok else 'missing (run docker build)'}"
            if docker_ok
            else f"unavailable ({docker_ver or 'daemon not running'})"
        ),
    })

    # Models check (never print secrets)
    model_rows: list[dict[str, Any]] = []
    any_key = False
    for alias, prof in sorted(models.items()):
        has_key = bool(registry.resolve_api_key(prof)) or (not prof.api_key_env and not prof.credential_ref)
        if has_key:
            any_key = True
        model_rows.append({
            "alias": alias,
            "model": prof.model,
            "protocol": prof.protocol,
            "source": prof.source,
            "default": alias == default_alias,
            "key_configured": has_key,
            "pricing_status": prof.pricing_status,
            "pricing_configured": prof.pricing_per_token() is not None,
            "max_concurrency": prof.max_concurrency,
        })
    default_exists = default_alias in models
    checks.append({
        "name": "models",
        "ok": any_key and default_exists,
        "detail": (
            f"default={default_alias} (source={cfg_bundle['sources'].get('default_model')}); "
            f"{sum(1 for r in model_rows if r['key_configured'])}/{len(model_rows)} ready"
            + ("" if default_exists else " [WARNING: default model alias not found]")
        ),
    })

    # Optional extras
    extras = {
        "mcp_sdk": _has_module("mcp"),
        "ui_backend": _has_module("fastapi") and _has_module("uvicorn"),
    }
    mcp_note = 'installed' if extras["mcp_sdk"] else 'not installed (pip install "rill-agent[mcp]")'
    ui_note = 'installed' if extras["ui_backend"] else 'not installed (pip install "rill-agent[ui]")'
    checks.append({
        "name": "optional_extras",
        "ok": True,
        "detail": f"mcp={mcp_note}, ui={ui_note}",
    })

    # Extensions (Skills & Declarative Plugins v1)
    plug_reg = PluginRegistry(home=home, workspace=workspace)
    skill_reg = SkillRegistry(home=home, workspace=workspace)
    plugins_list = plug_reg.list_plugins(include_untrusted=True)
    skills_list = skill_reg.list_skills(include_untrusted=True)
    active_plugins = sum(1 for p in plugins_list if p.active)
    untrusted_plugins = [p.name for p in plugins_list if not p.trusted]
    active_skills = sum(1 for s in skills_list if s.active)
    untrusted_skills = [s.name for s in skills_list if not s.trusted]
    ext_detail = (
        f"skills={active_skills}/{len(skills_list)} active, "
        f"plugins={active_plugins}/{len(plugins_list)} active"
    )
    if untrusted_skills or untrusted_plugins:
        ext_detail += f" (untrusted workspace items: {len(untrusted_skills)} skills, {len(untrusted_plugins)} plugins)"
    checks.append({
        "name": "extensions",
        "ok": True,
        "detail": ext_detail,
    })

    return {
        "version": __version__,
        "ok": all(c["ok"] for c in checks if c["name"] in ("python", "shell", "models")),
        "checks": checks,
        "extensions": {
            "skills_total": len(skills_list),
            "skills_active": active_skills,
            "skills_untrusted": untrusted_skills,
            "plugins_total": len(plugins_list),
            "plugins_active": active_plugins,
            "plugins_untrusted": untrusted_plugins,
        },
        "models": model_rows,
        "config": cfg_bundle,
        "extras": extras,
    }


def format_doctor_text(report: dict[str, Any]) -> str:
    lines = [f"Rill Doctor (v{report['version']}) — {'READY' if report['ok'] else 'NEEDS ATTENTION'}", ""]
    for c in report["checks"]:
        mark = "[OK]  " if c["ok"] else "[WARN]"
        lines.append(f"  {mark} {c['name']:16s} {c['detail']}")
    lines.append("")
    lines.append("Configured Models:")
    for m in report["models"]:
        star = "*" if m["default"] else " "
        ready = "ready" if m["key_configured"] else "missing key"
        lines.append(
            f"  {star} {m['alias']:14s} model={m['model']:22s} proto={m['protocol']:16s} "
            f"conc={m['max_concurrency']} price={m['pricing_status']:8s} src={m['source']:10s} [{ready}]"
        )
    blocked = report["config"].get("blocked_workspace_keys") or []
    if blocked:
        lines.append("")
        lines.append(
            f"  [TRUST] Untrusted workspace config keys ignored: {', '.join(blocked)} "
            "(run `rill config trust` to authorize)."
        )
    return "\n".join(lines)
