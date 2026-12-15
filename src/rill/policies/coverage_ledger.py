"""∀ (Universal) Coverage Ledger — Active SLAM frontier tracking for Code Auditing.

Addresses the fundamental conflict between existential goal-seeking (∃, CTF) and
universal coverage exploration (∀, Code Audit / multi-track vulnerability hunting):
- Seeds `.rill/coverage.json` with all auditable source files in the workspace.
- Passively observes bash commands to mark inspected files (`unseen` -> `skimmed`),
  while allowing the agent to mark files `deep` / `verified_vuln` / `verified_safe`.
- Enforces a soft termination gate in `before_finish_hook`: if auditable files remain
  unseen below `min_coverage_ratio`, returns a single-line `[harness]` reminder listing
  the unexplored frontier instead of allowing premature termination.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

SOURCE_EXTENSIONS = {
    ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx",
    ".py", ".go", ".rs", ".java", ".kt", ".js", ".ts", ".ets",
    ".php", ".rb", ".cs", ".swift", ".m", ".mm",
}
SKIP_DIRS = {
    ".git", ".rill", ".freehand", ".venv", "venv", "node_modules",
    "__pycache__", "build", "dist", "out", "target", ".pytest_cache",
}
VALID_STATUSES = ("unseen", "skimmed", "deep", "verified_vuln", "verified_safe")


class CoverageLedgerModule:
    def __init__(
        self,
        workdir: Path,
        *,
        min_coverage_ratio: float = 0.85,
        max_seed_files: int = 200,
        silent: bool = True,
        storage_dir: Path | None = None,
    ) -> None:
        self.workdir = Path(workdir).resolve()
        self.min_coverage_ratio = min_coverage_ratio
        self.max_seed_files = max_seed_files
        self.silent = silent
        self.rill_dir = Path(storage_dir) if storage_dir is not None else (self.workdir / ".rill")
        self.path = self.rill_dir / "coverage.json"
        self.rill_dir.mkdir(parents=True, exist_ok=True)
        self.files: dict[str, dict[str, Any]] = {}
        self._seed()

    def _seed(self) -> None:
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("files"), dict):
                    self.files = loaded["files"]
                    return
            except (OSError, json.JSONDecodeError):
                pass

        found: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(self.workdir, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in SKIP_DIRS)
            for fn in sorted(filenames):
                p = Path(dirpath) / fn
                if p.suffix.lower() not in SOURCE_EXTENSIONS:
                    continue
                found.append(p)
                if len(found) >= self.max_seed_files:
                    break
            if len(found) >= self.max_seed_files:
                break

        for p in found:
            rel = p.relative_to(self.workdir).as_posix()
            try:
                lines = sum(1 for _ in p.open("rb"))
            except OSError:
                lines = 0
            self.files[rel] = {
                "status": "unseen",
                "lines": lines,
                "touches": 0,
                "notes": "",
            }
        self._save()

    def _save(self) -> None:
        payload = {
            "updated_at": round(time.time(), 3),
            "summary": self.stats(),
            "files": self.files,
        }
        self.path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    def _reload_if_edited(self) -> None:
        if not self.path.exists():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("files"), dict):
                self.files = loaded["files"]
        except (OSError, json.JSONDecodeError):
            pass

    def mark(self, rel_path: str, status: str, notes: str = "") -> None:
        if status not in VALID_STATUSES:
            raise ValueError(f"invalid status: {status}")
        self._reload_if_edited()
        entry = self.files.setdefault(rel_path, {"status": "unseen", "lines": 0, "touches": 0, "notes": ""})
        entry["status"] = status
        entry["touches"] = int(entry.get("touches", 0)) + 1
        if notes:
            entry["notes"] = notes
        self._save()

    def stats(self) -> dict[str, Any]:
        total = len(self.files)
        unseen = [k for k, v in self.files.items() if v.get("status") == "unseen"]
        covered = total - len(unseen)
        ratio = (covered / total) if total > 0 else 1.0
        return {
            "total_files": total,
            "covered_files": covered,
            "unseen_files": len(unseen),
            "coverage_ratio": round(ratio, 3),
        }

    def prompt_addon(self) -> str:
        if self.silent:
            return ""
        st = self.stats()
        return (
            f"\n\nCoverage target (∀ audit): {st['total_files']} auditable source files in workspace. "
            "Inspect all relevant files before concluding and exclude safe/guarded code."
        )

    def on_bash_detail(self, cmd: str, rc: int, dur: float, outfile: Path, text: str) -> str | None:
        self._reload_if_edited()
        changed = False
        # Mark files whose path or basename appears in the command or output (e.g. cat/head/nl/grep/rg/sed)
        inspect_cmd = bool(re.search(r"\b(cat|head|tail|sed|nl|awk|grep|rg|less|more|python|python3|py|view|bat|type|Get-Content)\b", cmd))
        for rel, meta in self.files.items():
            base = Path(rel).name
            mentioned_in_cmd = (rel in cmd) or (base in cmd)
            # Wildcard reads like `cat *.cpp *.h` or `head -n 200 *`
            wildcard_read = inspect_cmd and ("*" in cmd or "-r" in cmd or "-rn" in cmd) and (
                (base in text) or (rel in text) or len(self.files) <= 12
            )
            if mentioned_in_cmd or wildcard_read:
                meta["touches"] = int(meta.get("touches", 0)) + 1
                if meta.get("status") == "unseen":
                    meta["status"] = "skimmed"
                changed = True
        if changed:
            self._save()
        return None

    def before_finish(self, agent: Any, reply: str) -> str | None:
        self._reload_if_edited()
        # Also mark any file explicitly referenced in the final reply as reviewed if already touched
        st = self.stats()
        if st["total_files"] == 0:
            return None
        # For small codebases (<= 20 files), require 100% file inspection; otherwise min_coverage_ratio
        target_ratio = 1.0 if st["total_files"] <= 20 else self.min_coverage_ratio
        if st["coverage_ratio"] >= target_ratio:
            return None
        unseen = [k for k, v in self.files.items() if v.get("status") == "unseen"]
        preview = ", ".join(unseen[:10])
        more = f" (+{len(unseen) - 10} more)" if len(unseen) > 10 else ""
        return (
            f"[harness] coverage gate: {st['covered_files']}/{st['total_files']} files inspected "
            f"({st['coverage_ratio']*100:.0f}% < {target_ratio*100:.0f}%). Unseen frontier: {preview}{more}. "
            "Inspect the remaining unseen files (or verify they are out of scope) before finishing."
        )
