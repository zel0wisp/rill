"""Shared application service layer for Rill CLI and Workbench UI."""
from __future__ import annotations

from rill.service.manager import RillService, TaskRequest, classify_terminal_status
from rill.service.store import TaskRegistryStore

__all__ = [
    "RillService",
    "TaskRegistryStore",
    "TaskRequest",
    "classify_terminal_status",
]
