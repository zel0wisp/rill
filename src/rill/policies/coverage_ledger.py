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
HEADER_EXTENSIONS = {".h", ".hh", ".hpp", ".hxx"}
SKIP_DIRS = {
    ".git", ".rill", ".freehand", ".venv", "venv", "node_modules",
    "__pycache__", "build", "dist", "out", "target", ".pytest_cache",
    "test", "tests", "unittest", "fuzztest", "moduletest", "systemtest",
    "mock", "mocks", "benchmark", "benchmarks", "third_party",
}
VALID_STATUSES = ("unseen", "skimmed", "deep", "verified_vuln", "verified_safe")


def _is_test_path(rel_posix: str) -> bool:
    low = rel_posix.lower()
    parts = [p for p in low.split("/") if p]
    if any(p in ("test", "tests", "unittest", "fuzztest", "moduletest", "systemtest", "mock", "mocks", "benchmark", "benchmarks") for p in parts[:-1]):
        return True
    base = parts[-1] if parts else low
    return base.startswith("test_") or "_test." in base or "_unittest." in base or "_fuzz." in base


class CoverageLedgerModule:
    def __init__(
        self,
        workdir: Path,
        *,
        min_coverage_ratio: float = 0.85,
        max_seed_files: int = 200,
        silent: bool = True,
        storage_dir: Path | None = None,
        confirmed_count_fn: Any = None,
    ) -> None:
        self.workdir = Path(workdir).resolve()
        self.min_coverage_ratio = min_coverage_ratio
        self.max_seed_files = max_seed_files
        self.silent = silent
        self.confirmed_count_fn = confirmed_count_fn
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

        impl_files: list[Path] = []
        header_files: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(self.workdir, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d.lower() not in SKIP_DIRS)
            for fn in sorted(filenames):
                p = Path(dirpath) / fn
                ext = p.suffix.lower()
                if ext not in SOURCE_EXTENSIONS:
                    continue
                rel = p.relative_to(self.workdir).as_posix()
                if _is_test_path(rel):
                    continue
                if ext in HEADER_EXTENSIONS:
                    header_files.append(p)
                else:
                    impl_files.append(p)

        # For small/medium codebases (<= 24 total production files), track every source + header file.
        # For large codebases (> 24 files), prioritize implementation files over boilerplate headers so
        # coverage tracking never wastes turns forcing reads of pure interface declarations.
        total_prod = len(impl_files) + len(header_files)
        if total_prod <= 24:
            found = sorted([*impl_files, *header_files])[: self.max_seed_files]
        else:
            found = impl_files[: self.max_seed_files]
            if len(found) < self.max_seed_files and len(impl_files) < 12:
                found.extend(header_files[: self.max_seed_files - len(found)])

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
        st = self.stats()
        total = int(st["total_files"])
        if total == 0:
            return None
        confirmed = 0
        if callable(self.confirmed_count_fn):
            try:
                confirmed = int(self.confirmed_count_fn() or 0)
            except Exception:
                confirmed = 0
        # Scale target coverage cleanly by codebase size so small/medium multi-bug suites stay at 100%,
        # while large real-world repositories (e.g. 50-1000+ files) never waste turns reading boilerplate
        # after already exploring the hot attack surface and confirming genuine vulnerabilities.
        if total <= 24:
            target_ratio = 1.0
        elif total <= 60:
            target_ratio = min(self.min_coverage_ratio, 0.30 if confirmed > 0 else 0.50)
        else:
            target_ratio = min(self.min_coverage_ratio, 0.20 if confirmed > 0 else 0.30)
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
