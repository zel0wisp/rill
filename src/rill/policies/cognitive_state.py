"""History / State / Evidence cognitive separation module.

Solves the "Is Fact really a fact?" context-distortion failure mode:
- Separates raw History (session logs) and Evidence (saved tool outputs / file:line)
  from structured working State (.rill/state.json).
- Enforces epistemic tags: Observed, Hypothesis, Verified, Refuted, Unknown.
- Requires explicit preconditions (e.g., caller identity / auth state) and evidence IDs
  so a 403 under one user is never compressed into "endpoint inaccessible".
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

VALID_KINDS = ("Observed", "Hypothesis", "Verified", "Refuted", "Unknown")


class CognitiveStateStore:
    def __init__(self, workdir: Path, *, storage_dir: Path | None = None) -> None:
        self.workdir = Path(workdir)
        self.rill_dir = Path(storage_dir) if storage_dir is not None else (self.workdir / ".rill")
        self.path = self.rill_dir / "state.json"
        self.evidence_index = self.rill_dir / "evidence.jsonl"
        self.rill_dir.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self._save({"entries": [], "updated_at": time.time()})

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("entries"), list):
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return {"entries": [], "updated_at": time.time()}

    def _save(self, data: dict[str, Any]) -> None:
        data["updated_at"] = round(time.time(), 3)
        self.path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    def register_evidence(self, evidence_id: str, command: str, exit_code: int, output_path: Path, chars: int) -> None:
        rec = {
            "id": evidence_id,
            "ts": round(time.time(), 3),
            "command": command[:300],
            "exit_code": exit_code,
            "path": str(output_path),
            "chars": chars,
        }
        with open(self.evidence_index, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def add(
        self,
        kind: str,
        claim: str,
        *,
        evidence_id: str = "",
        preconditions: str = "",
        location: str = "",
    ) -> str:
        if kind not in VALID_KINDS:
            raise ValueError(f"kind must be one of {VALID_KINDS}, got {kind!r}")
        data = self.load()
        eid = f"S{len(data['entries']) + 1:03d}"
        data["entries"].append({
            "id": eid,
            "kind": kind,
            "claim": claim,
            "preconditions": preconditions,
            "evidence_id": evidence_id,
            "location": location,
            "ts": round(time.time(), 3),
        })
        self._save(data)
        return eid

    def refute(self, entry_id: str, reason: str, evidence_id: str = "") -> bool:
        data = self.load()
        for item in data["entries"]:
            if item.get("id") == entry_id:
                item["previous_kind"] = item.get("kind")
                item["kind"] = "Refuted"
                item["refutation_reason"] = reason
                if evidence_id:
                    item["refutation_evidence_id"] = evidence_id
                item["refuted_at"] = round(time.time(), 3)
                self._save(data)
                return True
        return False

    def summary_line(self) -> str:
        data = self.load()
        counts = {k: 0 for k in VALID_KINDS}
        for item in data["entries"]:
            k = item.get("kind")
            if k in counts:
                counts[k] += 1
        return (
            f"state(.rill/state.json): "
            f"Observed={counts['Observed']} Hypothesis={counts['Hypothesis']} "
            f"Verified={counts['Verified']} Refuted={counts['Refuted']} Unknown={counts['Unknown']}"
        )


class CognitiveStateModule:
    """Attaches passive epistemic evidence indexing & optional state tracking to an Agent.

    Follows the Less-Than-Nothing principle: silent by default (0 extra prompt tokens,
    no bookkeeping turns); tracks all tool outputs in `.rill/evidence.jsonl` passively.
    """

    def __init__(self, workdir: Path, *, silent: bool = True, storage_dir: Path | None = None) -> None:
        self.store = CognitiveStateStore(workdir, storage_dir=storage_dir)
        self.silent = silent
        self._ev_seq = 0

    def prompt_addon(self) -> str:
        if self.silent:
            return ""
        return (
            "\n\nEpistemic discipline: Separate Observed facts (with preconditions and evidence), "
            "unproven Hypotheses, and tool/PoC-Verified conclusions. Never promote a condition-specific "
            "error (e.g., 403 under one caller) into a universal fact."
        )

    def on_bash_detail(self, cmd: str, rc: int, dur: float, outfile: Path, text: str) -> str | None:
        self._ev_seq += 1
        ev_id = f"E{self._ev_seq:03d}"
        self.store.register_evidence(ev_id, cmd, rc, outfile, len(text))
        return None
