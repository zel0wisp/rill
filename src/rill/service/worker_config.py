"""Resident worker, recovery and global-budget settings (`<RILL_HOME>/worker.json`).

This file is deliberately separate from `config.json`: it describes *how* the
resident worker daemon schedules, recovers and accounts for background work.
Budget limits default to ``None`` (unlimited) — Rill never invents a spending
authorization on the user's behalf.
"""
from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rill.config.settings import get_rill_home

DEFAULT_WORKER_SETTINGS: dict[str, dict[str, Any]] = {
    "worker": {
        "max_concurrent_tasks": 1,
        "max_concurrent_tasks_per_workspace": 1,
        "auto_recover": True,
        "max_retries": 5,
        "heartbeat_interval_s": 5.0,
        "stale_after_s": 30.0,
        "poll_interval_s": 0.5,
        "retry_backoff_base_s": 5.0,
        "retry_backoff_max_s": 300.0,
        "shutdown_grace_s": 30.0,
        "shutdown_cancel_wait_s": 10.0,
        "misfire_grace_s": 300.0,
        "max_concurrent_schedules": 1,
    },
    "recovery": {
        # Interrupted tasks (child crashed / worker killed mid-wave) are paused for
        # explicit user review. Enabling this would auto-resume them, which is unsafe
        # for operations with external side effects; kept off by default.
        "auto_resume_interrupted": False,
    },
    "budget": {
        "daily_limit_usd": None,
        "monthly_limit_usd": None,
        "timezone": "UTC",
        # When a global limit is configured, requests to models with unknown pricing
        # cannot be bounded: "block" refuses them, "allow" lets them run and records
        # the unverifiable cost honestly.
        "unknown_pricing_policy": "block",
    },
}

_INT_KEYS = {
    "max_concurrent_tasks", "max_concurrent_tasks_per_workspace", "max_retries",
    "max_concurrent_schedules",
}
_BOOL_KEYS = {"auto_recover", "auto_resume_interrupted"}
_FLOAT_POS_KEYS = {
    "heartbeat_interval_s", "stale_after_s", "poll_interval_s", "retry_backoff_base_s",
    "retry_backoff_max_s", "shutdown_grace_s", "shutdown_cancel_wait_s", "misfire_grace_s",
}
_BUDGET_LIMIT_KEYS = {"daily_limit_usd", "monthly_limit_usd"}

# Legacy flat keys accepted inside the "worker" section for convenience.
_TOP_LEVEL_ALIASES: dict[str, str] = {
    "budget": "budget",
    "recovery": "recovery",
    "worker": "worker",
}

_locks_guard = threading.Lock()
_path_locks: dict[str, threading.Lock] = {}


def _path_lock(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _locks_guard:
        return _path_locks.setdefault(key, threading.Lock())


def worker_config_path(home: Path | None = None) -> Path:
    base = Path(home) if home is not None else get_rill_home()
    return base / "worker.json"


def default_worker_config() -> dict[str, dict[str, Any]]:
    return copy.deepcopy(DEFAULT_WORKER_SETTINGS)


def _merge_defaults(data: Any) -> dict[str, dict[str, Any]]:
    merged = default_worker_config()
    if not isinstance(data, dict):
        return merged
    for section, defaults in DEFAULT_WORKER_SETTINGS.items():
        raw = data.get(section)
        if isinstance(raw, dict):
            for key in defaults:
                if key in raw:
                    merged[section][key] = raw[key]
    return merged


def _validate_bool(key: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{key} 必须是 true 或 false。")
    return value


def validate_worker_config(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Validate and normalise a config dict; raises ValueError with a clear message."""
    if not isinstance(cfg, dict):
        raise ValueError("worker 配置必须是 JSON 对象。")
    out = default_worker_config()
    unknown_sections = set(cfg) - set(DEFAULT_WORKER_SETTINGS)
    if unknown_sections:
        raise ValueError(f"未知配置段: {sorted(unknown_sections)}")
    for section, defaults in DEFAULT_WORKER_SETTINGS.items():
        raw = cfg.get(section, {})
        if not isinstance(raw, dict):
            raise ValueError(f"配置段 {section} 必须是对象。")
        unknown = set(raw) - set(defaults)
        if unknown:
            raise ValueError(f"未知配置项 {section}.{sorted(unknown)}")
        for key, default in defaults.items():
            value = raw.get(key, default)
            dotted = f"{section}.{key}"
            if section == "worker":
                if key in _INT_KEYS:
                    if type(value) is not int or value < (0 if key == "max_retries" else 1):
                        raise ValueError(f"{dotted} 必须是正整数。")
                elif key in _BOOL_KEYS:
                    value = _validate_bool(dotted, value)
                elif key in _FLOAT_POS_KEYS:
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) <= 0:
                        raise ValueError(f"{dotted} 必须是正数。")
                    value = float(value)
            elif section == "recovery":
                value = _validate_bool(dotted, value)
            elif section == "budget":
                if key in _BUDGET_LIMIT_KEYS:
                    if value is not None:
                        if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) < 0:
                            raise ValueError(f"{dotted} 必须为非负金额或 null（不限制）。")
                        value = float(value)
                elif key == "timezone":
                    if not isinstance(value, str) or not value.strip():
                        raise ValueError("budget.timezone 必须是 IANA 时区名，例如 UTC 或 Asia/Shanghai。")
                    try:
                        ZoneInfo(value.strip())
                    except (ZoneInfoNotFoundError, ValueError) as exc:
                        raise ValueError(
                            f"未知时区 {value!r}。请使用 IANA 名称（如 Asia/Shanghai）；"
                            "Windows 上需安装 tzdata。"
                        ) from exc
                    value = value.strip()
                elif key == "unknown_pricing_policy":
                    if value not in ("block", "allow"):
                        raise ValueError("budget.unknown_pricing_policy 必须是 block 或 allow。")
            out[section][key] = value
    if out["worker"]["poll_interval_s"] > out["worker"]["heartbeat_interval_s"]:
        raise ValueError("worker.poll_interval_s 不能大于 heartbeat_interval_s。")
    return out


def load_worker_config(home: Path | None = None, *, strict: bool = True) -> dict[str, dict[str, Any]]:
    """Load `<RILL_HOME>/worker.json`, filling defaults for absent keys.

    A missing file returns defaults. A corrupt file raises ValueError when strict
    (never silently resets the user's limits/config).
    """
    path = worker_config_path(home)
    if not path.is_file():
        return default_worker_config()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        if strict:
            raise ValueError(f"无法读取 worker 配置 {path}: {exc}") from exc
        return default_worker_config()
    if not isinstance(data, dict):
        if strict:
            raise ValueError(f"worker 配置 {path} 不是 JSON 对象。")
        return default_worker_config()
    merged = _merge_defaults(data)
    if strict:
        return validate_worker_config(merged)
    return merged


def save_worker_config(home: Path | None, cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    path = worker_config_path(home)
    validated = validate_worker_config(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _path_lock(path):
        from rill.core.fs import write_json_atomic

        write_json_atomic(path, validated, indent=2)
    return validated


def update_worker_config(home: Path | None, patch: dict[str, Any], *, base: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Apply a nested patch ``{"worker": {...}, "budget": {...}}`` and persist it."""
    current = copy.deepcopy(base) if base is not None else load_worker_config(home)
    for section, values in patch.items():
        if section not in current:
            raise ValueError(f"未知配置段: {section}")
        if not isinstance(values, dict):
            raise ValueError(f"配置段 {section} 必须是对象。")
        for key, value in values.items():
            if key not in current[section]:
                raise ValueError(f"未知配置项 {section}.{key}")
            current[section][key] = value
    return save_worker_config(home, current)
