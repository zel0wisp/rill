"""Unified configuration, workspace trust authorization, and custom model registry for Rill."""
from __future__ import annotations

from rill.config.models import BUILTIN_MODELS, ModelProfile, ModelRegistry
from rill.config.settings import (
    CONFIG_DEFAULTS,
    SENSITIVE_WORKSPACE_KEYS,
    TrustStore,
    get_rill_home,
    init_user_config,
    resolve_config,
    save_user_config_value,
)

__all__ = [
    "BUILTIN_MODELS",
    "CONFIG_DEFAULTS",
    "ModelProfile",
    "ModelRegistry",
    "SENSITIVE_WORKSPACE_KEYS",
    "TrustStore",
    "get_rill_home",
    "init_user_config",
    "resolve_config",
    "save_user_config_value",
]
