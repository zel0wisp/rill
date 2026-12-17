"""Declarative extension system (Skills & Plugins v1) for Rill.

Layers cleanly on top of `rill.config.settings` (`TrustStore`, `get_rill_home`)
without importing `rill.packs`, `rill.workbench`, or any web/MCP server runtime.
"""
from __future__ import annotations

from rill.extensions.plugins import (
    ExtensionConflictError,
    PluginInfo,
    PluginRegistry,
    SOURCE_PRIORITY,
    validate_extension_name,
)
from rill.extensions.skills import (
    SkillInfo,
    SkillRegistry,
    parse_skill_markdown,
)

__all__ = [
    "ExtensionConflictError",
    "PluginInfo",
    "PluginRegistry",
    "SOURCE_PRIORITY",
    "SkillInfo",
    "SkillRegistry",
    "parse_skill_markdown",
    "validate_extension_name",
]
