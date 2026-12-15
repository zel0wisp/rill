"""Optional security audit playbooks (model-selectable, NEVER framework-enforced).

Inspired by pluggable `SKILL.md` knowledge packs: exposes proven patterns like sharded large-repo
auditing and adversarial cross-verification as opt-in references the model may inspect or ignore.
"""
from __future__ import annotations

SECURITY_PLAYBOOKS: dict[str, dict[str, str]] = {
    "sharded-audit": {
        "name": "sharded-audit",
        "summary": "Optional playbook for exhaustive coverage on large (>40 file) multi-subsystem C/C++/Go/Rust repos.",
        "body": (
            "1. Map attack surface first (`python -m rill.packs.security.tools map <dir>`) to prioritize parser/IPC/auth/syscall hotspots.\n"
            "2. Partition unseen hotspots into disjoint shards and delegate parallel reads (recording findings/refuted leads to ledger).\n"
            "3. Before reporting any candidate, inspect cross-file callers, guards, locks, and allowlists (`python -m rill.packs.security.tools callers`).\n"
            "4. Persist deliverables incrementally to disk and validate syntax/diffs before claiming completion."
        ),
    },
    "adversarial-verify": {
        "name": "adversarial-verify",
        "summary": "Optional skeptical verification playbook to eliminate false positives on guarded/decoy functions.",
        "body": (
            "1. Assume every initial vulnerability candidate is a false positive until proven reachable from untrusted input.\n"
            "2. Trace callers upstream to check for length/bounds/overflow guards, allowlists, mutex/shared_ptr lifetime guarantees, and privilege checks.\n"
            "3. Record refuted candidates with exact location and guard evidence so neither you nor teammates re-investigate them."
        ),
    },
}


def list_playbooks() -> list[dict[str, str]]:
    return [{"name": p["name"], "summary": p["summary"]} for p in SECURITY_PLAYBOOKS.values()]


def get_playbook(name: str) -> str | None:
    p = SECURITY_PLAYBOOKS.get(name)
    return p["body"] if p else None
