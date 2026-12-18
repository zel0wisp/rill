"""Zero-token deterministic static attack surface mapper & shard partitioner.

Solves the "drinking the ocean through a 200-line `sed` straw" bottleneck on 500-2000+
file repositories (like OpenHarmony C/C++ subsystems):
- Scans all auditable source files (skipping tests/mocks/fuzz/build) in <1s at 0 LLM tokens.
- Scores each file by concrete security-relevant attack-surface signals (IPC/Binder stubs,
  Parcel deserialization, raw memory copies/allocs, lifetime/locking, auth checks, parsers).
- Partitions the repository into prioritized shards of 8-20 files each (matching Rill's
  proven golden short-session zone) and writes `surface_map.json` + a compact (<500 token)
  radar summary for Turn 1.
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

SOURCE_EXTS = {
    ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx",
    ".py", ".go", ".rs", ".java", ".kt", ".js", ".ts", ".ets",
}
SKIP_DIR_NAMES = {
    ".git", ".rill", ".freehand", ".venv", "venv", "node_modules", "__pycache__",
    "build", "dist", "out", "target", "test", "tests", "unittest", "moduletest",
    "fuzztest", "benchmark", "mock", "mocks", "demo", "samples", "example", "examples",
    "third_party", "docs",
}

SIGNAL_RULES: list[tuple[str, int, re.Pattern[str]]] = [
    (
        "ipc_entry",
        5,
        re.compile(
            r"\b(OnRemoteRequest|MessageParcel|ReadRawData|ReadBuffer|ReadUnpadBuffer|"
            r"Unmarshalling|Marshalling|IPCObjectStub|IRemoteStub|napi_get_cb_info|"
            r"HdiService|OnDataEvent|Handle\w*Request|Cmd\w+)\b"
        ),
    ),
    (
        "auth_boundary",
        4,
        re.compile(
            r"\b(GetCallingTokenID|GetCallingUid|GetCallingPid|VerifyAccessToken|"
            r"CheckPermission|IsSystemApp|AccessTokenKit|system\s*\(|popen\s*\(|execv)\b"
        ),
    ),
    (
        "mem_danger",
        3,
        re.compile(
            r"\b(memcpy|memcpy_s|memmove|memmove_s|strcpy|sprintf|snprintf|"
            r"malloc|calloc|realloc|alloca|reinterpret_cast|new\s+\w+\s*\[|delete\s*\[?\]?|\bfree\s*\()"
        ),
    ),
    (
        "lifetime_sync",
        2,
        re.compile(
            r"\b(std::mutex|lock_guard|unique_lock|ffrt|std::thread|Session|"
            r"Callback|Listener|OnShutdown|CloseSession|DeleteSession|Release\w*|Destroy\w*)\b"
        ),
    ),
    (
        "parser_vm",
        3,
        re.compile(
            r"\b(Parse\w*|Decode\w*|Deserialize\w*|TypedArray|ArrayBuffer|ByteLength|"
            r"Regexp|JsonParser|Stringifier|TaggedValue|JSTaggedValue|Allocate\w*)\b"
        ),
    ),
]


def _is_skipped_path(rel_parts: tuple[str, ...]) -> bool:
    for part in rel_parts[:-1]:
        low = part.lower()
        if low.startswith(".") or low in SKIP_DIR_NAMES or low.endswith("test") or low.endswith("tests"):
            return True
    fname = rel_parts[-1].lower()
    if fname.endswith("_test.cpp") or fname.endswith("_test.c") or fname.startswith("test_"):
        return True
    return False


def build_surface_map(
    repo_root: Path,
    *,
    focus_subdir: str | None = None,
    max_shard_files: int = 16,
    max_shards: int = 16,
    max_file_bytes: int = 512_000,
    max_files_scanned: int = 4000,
    max_scan_s: float = 10.0,
) -> dict[str, Any]:
    """Deterministically map and shard auditable attack surfaces of a codebase (0 LLM tokens).

    Bounded by `max_file_bytes`, `max_files_scanned`, and `max_scan_s` so pointing at a huge
    multi-GB monorepo never blocks startup or causes OOM.
    """
    repo_root = Path(repo_root).resolve()
    scan_root = (repo_root / focus_subdir).resolve() if focus_subdir else repo_root
    if not scan_root.is_dir():
        scan_root = repo_root

    t0 = time.monotonic()
    scored_files: list[dict[str, Any]] = []
    skipped_large_files = 0
    truncated = False
    truncation_reason = ""
    top_dirs: list[str] = []
    try:
        top_dirs = sorted(
            d.name for d in scan_root.iterdir()
            if d.is_dir() and not d.name.startswith(".") and d.name.lower() not in SKIP_DIR_NAMES
        )[:25]
    except OSError:
        top_dirs = []

    for dirpath, dirnames, filenames in os.walk(scan_root, followlinks=False):
        if max_scan_s > 0 and (time.monotonic() - t0) >= max_scan_s:
            truncated = True
            truncation_reason = f"scan time cap reached ({max_scan_s:.1f}s)"
            break
        # Prune skipped/hidden/test directories in-place so .git/objects, build/, node_modules/ are never walked
        dirnames[:] = sorted(
            d for d in dirnames
            if not d.startswith(".")
            and d.lower() not in SKIP_DIR_NAMES
            and not d.lower().endswith("test")
            and not d.lower().endswith("tests")
        )
        for fn in sorted(filenames):
            if max_files_scanned > 0 and len(scored_files) >= max_files_scanned:
                truncated = True
                truncation_reason = f"file scan cap reached ({max_files_scanned} files)"
                break
            p = Path(dirpath) / fn
            if p.suffix.lower() not in SOURCE_EXTS:
                continue
            try:
                rel_parts = p.relative_to(repo_root).parts
            except ValueError:
                continue
            if _is_skipped_path(rel_parts):
                continue
            try:
                if max_file_bytes > 0 and p.stat().st_size > max_file_bytes:
                    skipped_large_files += 1
                    continue
                raw = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue

            lines = raw.count("\n") + 1
            hits: dict[str, int] = {}
            score = 0
            for sig_name, weight, pat in SIGNAL_RULES:
                matches = pat.findall(raw)
                if matches:
                    # Diminishing-return cap per signal class so one huge boilerplate file doesn't drown others
                    capped = min(len(matches), 12)
                    hits[sig_name] = len(matches)
                    score += weight * capped

            # Bonus for implementation files (.c/.cpp/.cc) over pure headers
            if p.suffix.lower() in (".c", ".cc", ".cpp", ".cxx"):
                score = int(score * 1.25)

            rel = Path(*rel_parts).as_posix()
            parent_dir = str(Path(rel).parent.as_posix())
            scored_files.append({
                "path": rel,
                "dir": parent_dir,
                "lines": lines,
                "score": score,
                "signals": hits,
            })
        if truncated:
            break

    # Group by directory, splitting large directories into chunks of <= max_shard_files
    by_dir: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in scored_files:
        by_dir[item["dir"]].append(item)

    raw_shards: list[dict[str, Any]] = []
    for dname, items in by_dir.items():
        items.sort(key=lambda x: (-x["score"], -x["lines"], x["path"]))
        # Only include files with some signal or if small dir
        for i in range(0, len(items), max_shard_files):
            chunk = items[i : i + max_shard_files]
            shard_score = sum(x["score"] for x in chunk)
            shard_lines = sum(x["lines"] for x in chunk)
            sig_totals: dict[str, int] = defaultdict(int)
            for x in chunk:
                for k, v in x["signals"].items():
                    sig_totals[k] += v
            raw_shards.append({
                "dir": dname,
                "part": (i // max_shard_files) + 1,
                "score": shard_score,
                "file_count": len(chunk),
                "total_lines": shard_lines,
                "signals": dict(sig_totals),
                "top_files": [x["path"] for x in chunk[:6]],
                "files": [x["path"] for x in chunk],
            })

    raw_shards.sort(key=lambda s: (-s["score"], -s["file_count"], s["dir"]))
    shards = []
    for idx, sh in enumerate(raw_shards[:max_shards], 1):
        sh["shard_id"] = f"S{idx:02d}"
        shards.append(sh)

    scored_files.sort(key=lambda x: (-x["score"], x["path"]))
    return {
        "generated_at": round(time.time(), 3),
        "repo_root": str(repo_root),
        "focus_subdir": focus_subdir,
        "total_auditable_files": len(scored_files),
        "skipped_large_files": skipped_large_files,
        "truncated": truncated,
        "truncation_reason": truncation_reason,
        "top_dirs": top_dirs,
        "total_shards": len(raw_shards),
        "top_shards": shards,
        "top_hot_files": scored_files[:20],
    }


def render_compact_radar(surface_map: dict[str, Any], *, max_shards_shown: int = 10) -> str:
    """Render a compact (<450 token) attack-surface radar summary for Turn 1 context."""
    total_files = surface_map.get("total_auditable_files", 0)
    shards = surface_map.get("top_shards") or []
    trunc_note = ""
    if surface_map.get("truncated"):
        trunc_note = f" [partial: {surface_map.get('truncation_reason', 'cap reached')}; focus a subdir via `tools map <subdir>`]"
    lines = [
        f"Static Attack-Surface Radar (0-token pre-scan: {total_files} non-test source files, "
        f"{surface_map.get('total_shards', 0)} shards{trunc_note}):"
    ]
    if surface_map.get("truncated") and surface_map.get("top_dirs"):
        lines.append("  Top subdirs: " + ", ".join(surface_map["top_dirs"][:12]))
    show_full_paths = (0 < total_files <= 24)
    for sh in shards[:max_shards_shown]:
        sigs = ",".join(f"{k}={v}" for k, v in sorted((sh.get("signals") or {}).items()))
        if show_full_paths:
            sample = ", ".join(sh.get("files") or sh.get("top_files") or [])
        else:
            sample = ", ".join(Path(f).name for f in (sh.get("top_files") or [])[:4])
        lines.append(
            f"- {sh['shard_id']} [{sh['dir']}] ({sh['file_count']} files, {sh['total_lines']}L, "
            f"heat={sh['score']}, {sigs or 'low'}): {sample}"
        )
    if not show_full_paths:
        hot_files = surface_map.get("top_hot_files") or []
        if hot_files:
            top_rel = ", ".join(f"{hf['path']}({hf['lines']}L,h={hf['score']})" for hf in hot_files[:6])
            lines.append(f"  Top hot paths: {top_rel}")
    return "\n".join(lines)


class SurfaceMapModule:
    """Generates and persists `surface_map.json` before Turn 1."""

    def __init__(
        self,
        workdir: Path,
        *,
        focus_subdir: str | None = None,
        storage_dir: Path | None = None,
        cached_path: Path | None = None,
        max_shard_files: int = 16,
    ) -> None:
        self.workdir = Path(workdir).resolve()
        self.focus_subdir = focus_subdir
        self.rill_dir = Path(storage_dir) if storage_dir is not None else (self.workdir / ".rill")
        self.rill_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.rill_dir / "surface_map.json"
        loaded: dict[str, Any] | None = None
        if cached_path is not None:
            cp = Path(cached_path)
            if cp.is_file():
                try:
                    cand = json.loads(cp.read_text(encoding="utf-8"))
                    if (
                        isinstance(cand, dict)
                        and isinstance(cand.get("top_shards"), list)
                        and cand.get("focus_subdir") == focus_subdir
                    ):
                        loaded = cand
                except (OSError, json.JSONDecodeError):
                    loaded = None
        if loaded is not None:
            self.data = loaded
        else:
            self.data = build_surface_map(
                self.workdir,
                focus_subdir=focus_subdir,
                max_shard_files=max_shard_files,
            )
            if cached_path is not None:
                try:
                    cp = Path(cached_path)
                    cp.parent.mkdir(parents=True, exist_ok=True)
                    cp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")
                except OSError:
                    pass
        self.path.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")

    def env_vars(self) -> dict[str, str]:
        return {"RILL_SURFACE_MAP_FILE": str(self.path)}

    def prompt_addon(self) -> str:
        radar = render_compact_radar(self.data)
        return (
            f"\n\n{radar}\n"
            "Full shard file lists are in `$RILL_SURFACE_MAP_FILE` (or run `python -m rill.packs.security.tools map <dir>` on any subdirectory)."
        )
