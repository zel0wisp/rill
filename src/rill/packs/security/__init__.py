"""Rill Security Pack (L3): Security code auditing & CTF tools, hooks, and optional playbooks.

Loaded by default in the `security` profile; unmounted in the `neutral` and `objective`
profiles so core capabilities and security workflows remain cleanly decoupled.
"""
from __future__ import annotations

from rill.packs.security.hooks import register_security_bash_hooks
from rill.packs.security.playbooks import SECURITY_PLAYBOOKS, get_playbook, list_playbooks
from rill.packs.security.subagent import ReadOnlySecurityToolsModule, SubAgentCoordinatorModule
from rill.packs.security.surface_map import SurfaceMapModule

__all__ = [
    "ReadOnlySecurityToolsModule",
    "SECURITY_PLAYBOOKS",
    "SubAgentCoordinatorModule",
    "SurfaceMapModule",
    "get_playbook",
    "list_playbooks",
    "register_security_bash_hooks",
]
