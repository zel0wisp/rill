"""Unified configuration management and explicit workspace trust authorization.

Configuration precedence (highest to lowest):
  1. Environment overrides (`RILL_PROFILE`, `RILL_MODEL`, `RILL_SANDBOX`, `RILL_DOCKER_IMAGE`, `RILL_AIRGAP`)
  2. Workspace config (`<workspace>/.rill/config.json`) — sensitive keys require explicit user trust
  3. User global config (`~/.rill/config.json`, or `$RILL_HOME/config.json`)
  4. Built-in safe defaults (`CONFIG_DEFAULTS`)

Every resolved key tracks its provenance (`default | user | workspace | env`) so both CLI
and future UI clearly expose where each effective setting came from.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

CONFIG_DEFAULTS: dict[str, Any] = {
    "profile": "security",
    "mode": "audit",
    "default_model": "deepseek",
    "effort": "medium",
    "sandbox": "local",
    "docker_image": "rill-sandbox:latest",
    "airgap": False,
    "goal_tool": True,
    "team_tool": False,
    "settlement": True,
    "settlement_max_turns": 4,
    "max_turns": 30,
    "max_total_cost_usd": 0.40,
}

# Workspace config keys that can execute code, redirect traffic, or alter security boundaries.
# These are NEVER silently honored from an untrusted repository's `.rill/config.json`.
SENSITIVE_WORKSPACE_KEYS: frozenset[str] = frozenset({
    "sandbox",
    "docker_image",
    "airgap",
    "default_model",
    "mcp_servers",
    "plugins",
    "skills",
})

TRUST_SCOPES: tuple[str, ...] = ("config", "models", "skills", "mcp", "plugins")


def get_rill_home() -> Path:
    """Return Rill's user configuration home (`$RILL_HOME` or `~/.rill`)."""
    raw = os.environ.get("RILL_HOME", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".rill"


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _canonical_workspace(workspace: Path) -> str:
    return str(Path(workspace).expanduser().resolve())


class TrustStore:
    """Persists explicit user trust grants for workspace configs, skills, MCP servers, and plugins."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else (get_rill_home() / "trust.json")

    def load(self) -> dict[str, Any]:
        data = _load_json_dict(self.path)
        if not isinstance(data.get("workspaces"), dict):
            data["workspaces"] = {}
        return data

    def is_trusted(self, workspace: Path, scope: str = "config") -> bool:
        key = _canonical_workspace(workspace)
        entry = self.load()["workspaces"].get(key)
        if not isinstance(entry, dict):
            return False
        scopes = entry.get("scopes") or []
        return scope in scopes or "*" in scopes

    def scopes_for(self, workspace: Path) -> list[str]:
        """Return the explicitly granted scopes for one workspace (without wildcard expansion)."""
        key = _canonical_workspace(workspace)
        entry = self.load()["workspaces"].get(key)
        if not isinstance(entry, dict):
            return []
        scopes = entry.get("scopes") or []
        return sorted({str(scope) for scope in scopes if isinstance(scope, str)})

    def grant(self, workspace: Path, *, scopes: list[str] | tuple[str, ...] = TRUST_SCOPES, note: str = "") -> dict[str, Any]:
        key = _canonical_workspace(workspace)
        data = self.load()
        existing = data["workspaces"].get(key)
        if not isinstance(existing, dict):
            existing = {}
        # Trust grants are additive: adding a scope must never silently remove scopes
        # that the user already authorized for this workspace.
        merged_scopes = {s for s in (existing.get("scopes") or []) if isinstance(s, str)}
        merged_scopes.update(s for s in scopes if s in TRUST_SCOPES or s == "*")
        if not merged_scopes:
            raise ValueError("At least one valid trust scope is required")
        now = round(time.time(), 3)
        record = {
            "workspace": key,
            "scopes": sorted(merged_scopes),
            "granted_at": existing.get("granted_at", now),
            "updated_at": now,
            "note": note or str(existing.get("note") or ""),
        }
        data["workspaces"][key] = record
        _atomic_write_json(self.path, data)
        return record

    def revoke(self, workspace: Path, scopes: list[str] | tuple[str, ...] | None = None) -> bool:
        key = _canonical_workspace(workspace)
        data = self.load()
        entry = data["workspaces"].get(key)
        if not isinstance(entry, dict):
            return False
        if scopes is None:
            del data["workspaces"][key]
            _atomic_write_json(self.path, data)
            return True
        requested = {s for s in scopes if isinstance(s, str)}
        current = {s for s in (entry.get("scopes") or []) if isinstance(s, str)}
        if "*" in current and requested.intersection(TRUST_SCOPES):
            current = (current - {"*"}) | set(TRUST_SCOPES)
        remaining = current - requested
        if remaining == current:
            return False
        if remaining:
            entry["scopes"] = sorted(remaining)
            entry["updated_at"] = round(time.time(), 3)
            data["workspaces"][key] = entry
        else:
            del data["workspaces"][key]
        _atomic_write_json(self.path, data)
        return True

    def list_trusted(self) -> list[dict[str, Any]]:
        return list(self.load()["workspaces"].values())


def init_user_config(home: Path | None = None) -> dict[str, str]:
    """Initialize `~/.rill/` directory with starter config.json and models.json if missing."""
    base = Path(home) if home is not None else get_rill_home()
    base.mkdir(parents=True, exist_ok=True)
    cfg_path = base / "config.json"
    models_path = base / "models.json"
    trust_path = base / "trust.json"
    (base / "skills").mkdir(parents=True, exist_ok=True)
    (base / "plugins").mkdir(parents=True, exist_ok=True)

    if not cfg_path.exists():
        _atomic_write_json(cfg_path, dict(CONFIG_DEFAULTS))
    if not models_path.exists():
        _atomic_write_json(models_path, {"models": {}})
    if not trust_path.exists():
        _atomic_write_json(trust_path, {"workspaces": {}})
    return {
        "home": str(base),
        "config": str(cfg_path),
        "models": str(models_path),
        "trust": str(trust_path),
        "skills_dir": str(base / "skills"),
        "plugins_dir": str(base / "plugins"),
    }


def save_user_config_value(key: str, value: Any, *, home: Path | None = None) -> dict[str, Any]:
    if key not in CONFIG_DEFAULTS:
        raise ValueError(f"Unknown config key {key!r}. Supported keys: {sorted(CONFIG_DEFAULTS)}")
    if key == "max_total_cost_usd" and float(value) < 0:
        raise ValueError("max_total_cost_usd cannot be negative")
    base = Path(home) if home is not None else get_rill_home()
    cfg_path = base / "config.json"
    data = _load_json_dict(cfg_path)
    data[key] = value
    _atomic_write_json(cfg_path, data)
    return data


def _parse_env_bool(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


def resolve_config(
    *,
    workspace: Path | None = None,
    home: Path | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve effective config with per-key provenance and workspace trust enforcement."""
    base = Path(home) if home is not None else get_rill_home()
    env_map = os.environ if env is None else env
    trust = TrustStore(base / "trust.json")

    values: dict[str, Any] = dict(CONFIG_DEFAULTS)
    sources: dict[str, str] = {k: "default" for k in CONFIG_DEFAULTS}
    blocked_workspace_keys: list[str] = []

    user_cfg_path = base / "config.json"
    for k, v in _load_json_dict(user_cfg_path).items():
        if k in CONFIG_DEFAULTS:
            values[k] = v
            sources[k] = "user"

    ws_trusted = False
    ws_cfg_path: Path | None = None
    if workspace is not None:
        ws_cfg_path = Path(workspace) / ".rill" / "config.json"
        ws_trusted = trust.is_trusted(workspace, "config")
        ws_data = _load_json_dict(ws_cfg_path)
        for k, v in ws_data.items():
            if k not in CONFIG_DEFAULTS:
                continue
            if k in SENSITIVE_WORKSPACE_KEYS and not ws_trusted:
                blocked_workspace_keys.append(k)
                continue
            values[k] = v
            sources[k] = "workspace"

    env_bindings: list[tuple[str, str, Any]] = [
        ("RILL_PROFILE", "profile", str),
        ("RILL_MODE", "mode", str),
        ("RILL_MODEL", "default_model", str),
        ("RILL_EFFORT", "effort", str),
        ("RILL_SANDBOX", "sandbox", str),
        ("RILL_DOCKER_IMAGE", "docker_image", str),
        ("RILL_AIRGAP", "airgap", _parse_env_bool),
        ("RILL_MAX_TURNS", "max_turns", int),
        ("RILL_MAX_TOTAL_COST", "max_total_cost_usd", float),
    ]
    for env_key, cfg_key, caster in env_bindings:
        raw = env_map.get(env_key)
        if raw is not None and str(raw).strip() != "":
            try:
                parsed_val = caster(raw)
                if cfg_key == "max_total_cost_usd" and float(parsed_val) < 0:
                    raise ValueError("RILL_MAX_TOTAL_COST cannot be negative")
                values[cfg_key] = parsed_val
                sources[cfg_key] = f"env:{env_key}"
            except ValueError:
                if cfg_key == "max_total_cost_usd":
                    raise

    return {
        "values": values,
        "sources": sources,
        "paths": {
            "home": str(base),
            "user_config": str(user_cfg_path),
            "workspace_config": str(ws_cfg_path) if ws_cfg_path is not None else None,
        },
        "workspace_trusted": ws_trusted,
        "workspace_trust_scopes": trust.scopes_for(workspace) if workspace is not None else [],
        "blocked_workspace_keys": blocked_workspace_keys,
    }
