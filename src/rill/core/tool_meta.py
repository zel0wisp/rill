"""Unified tool metadata (L1 mechanism) for timeout classes, Guard, and Settlement gating.

Tools declare their own capabilities (`read_only`, `can_spawn`, `writes_state`, `timeout_class`,
`consumes_budget`, `allowed_in_settlement`) so the core runtime never needs hardcoded regexes
for domain-specific CLI commands.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class ToolMeta:
    name: str
    read_only: bool = False
    can_spawn: bool = False
    writes_state: bool = False
    timeout_class: str = "short"  # "short" | "long" | "extended"
    consumes_budget: bool = False
    allowed_in_settlement: bool = False


def default_bash_tool_meta() -> ToolMeta:
    return ToolMeta(
        name="bash",
        read_only=False,
        can_spawn=True,
        writes_state=True,
        timeout_class="short",
        consumes_budget=False,
        allowed_in_settlement=False,
    )


class ToolRegistry:
    """Registry mapping tool names to static ToolMeta and resolving generic timeout classes."""

    def __init__(
        self,
        *,
        short_timeout_s: int = 45,
        long_timeout_s: int = 300,
        extended_timeout_s: int = 600,
    ) -> None:
        self._metas: dict[str, ToolMeta] = {"bash": default_bash_tool_meta()}
        self._timeout_map: dict[str, int] = {
            "short": max(1, int(short_timeout_s)),
            "long": max(1, int(long_timeout_s)),
            "extended": max(1, int(extended_timeout_s)),
        }
        self._bash_classifiers: list[Callable[[str], str | None]] = []

    def register(self, meta: ToolMeta) -> None:
        self._metas[meta.name] = meta

    def get(self, name: str) -> ToolMeta:
        return self._metas.get(name, ToolMeta(name=name))

    def register_bash_timeout_classifier(self, fn: Callable[[str], str | None]) -> None:
        """Register an optional policy/pack classifier returning a timeout_class ('short'|'long'|'extended') or None."""
        self._bash_classifiers.append(fn)

    def resolve_timeout_s(self, tool_name: str, *, bash_command: str | None = None) -> int:
        meta = self.get(tool_name)
        tclass = meta.timeout_class
        if tool_name == "bash" and bash_command is not None:
            for fn in self._bash_classifiers:
                try:
                    override = fn(bash_command)
                except Exception:
                    override = None
                if override in self._timeout_map:
                    tclass = override
                    break
        return self._timeout_map.get(tclass, self._timeout_map["short"])

    def is_allowed_in_settlement(self, tool_name: str) -> bool:
        meta = self.get(tool_name)
        if meta.can_spawn and not meta.allowed_in_settlement:
            return False
        return bool(meta.allowed_in_settlement)

    def is_state_writing(self, tool_name: str) -> bool:
        return bool(self.get(tool_name).writes_state)

    def is_read_only(self, tool_name: str) -> bool:
        return bool(self.get(tool_name).read_only)

    def consumes_budget(self, tool_name: str) -> bool:
        return bool(self.get(tool_name).consumes_budget)
