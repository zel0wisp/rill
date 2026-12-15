"""Security-pack bash timeout classification and ledger-harvest recovery hints.

Mounted onto the L1 `Agent.tool_registry` only when the security pack is active — keeping
`rill.runtime.agent` 100% free of domain command regexes.
"""
from __future__ import annotations

import re
from typing import Any

_SECURITY_LONG_CMD_RE = re.compile(
    r"\brill\.packs\.security\.(?:subagent_cli|tools\s+(?:scan|verify))\b"
)


def register_security_bash_hooks(agent: Any) -> None:
    """Attach security-pack bash timeout classifier and ledger-harvest timeout hint to an Agent."""
    agent.tool_registry.register_bash_timeout_classifier(
        lambda cmd: "long" if _SECURITY_LONG_CMD_RE.search(cmd) else None
    )

    def _timeout_hint(cmd: str, timeout: int) -> str | None:
        if _SECURITY_LONG_CMD_RE.search(cmd):
            return (
                f"[killed after {timeout}s timeout — any completed sub-agents already persisted their findings "
                "to $RILL_LEDGER_FILE; run `python -m rill.packs.security.tools ledger` to harvest partial results before continuing]"
            )
        return None

    agent.timeout_hint_hook = _timeout_hint
