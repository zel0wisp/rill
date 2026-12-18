"""Generic, agent-callable 1-line security audit toolkit (`python -m rill.packs.security.tools`).

Exposes high-leverage deterministic static analysis and controlled sub-agent delegation
as low-friction single commands usable on ANY codebase (C/C++, Python, Go, Rust, JS/TS,
Java, ArkTS, etc.) across Linux, macOS, Windows, and Docker sandboxes:

  - `python -m rill.packs.security.tools map <dir>`            0-token attack-surface radar & shards
  - `python -m rill.packs.security.tools scan <dir>`           parallel shard scanning via governed sub-agents
  - `python -m rill.packs.security.tools verify <dir>`         Tier-2 skeptical verification + git blame
  - `python -m rill.packs.security.tools callers <dir> <sym>`  0-token cross-file definition, callers & guard context
  - `python -m rill.packs.security.tools trace <dir> <f:ln>`   0-token surgical function/callers/git-provenance tracer
  - `python -m rill.packs.security.tools ledger`               inspect persistent project ledger ($RILL_LEDGER_FILE)

Design invariants:
- Zero hardcoded paths, benchmarks, or platform-specific assumptions.
- All session metadata paths are resolved via environment variables (`$RILL_LEDGER_FILE`,
  `$RILL_BUDGET_FILE`, `$RILL_META_DIR`, `$RILL_PARENT_SESSION`) with safe fallbacks.
- Defensive source-code auditing only (no exploit payload generation).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from rill.packs.security.sharded_audit import (
    _norm_cwe,
    _resolve_blame_commit,
    _verify_git_commit,
    triage_ledger_candidates,
)
from rill.packs.security.subagent import (
    PersistentProjectLedger,
    SharedBudgetPool,
    spawn_subagent_batch,
    spawn_subagent_task,
)
from rill.packs.security.surface_map import (
    SKIP_DIR_NAMES,
    SOURCE_EXTS,
    _is_skipped_path,
    build_surface_map,
    render_compact_radar,
)
from rill.runner import load_dotenv

GUARD_PAT = re.compile(
    r"\b(if|check|bound|bounds|limit|max|min|size|len|length|capacity|null|nullptr|"
    r"lock|mutex|guard|assert|return|verify|permission|auth|token|uid|pid|sanitize|"
    r"overflow|underflow|sizeof|validate|is_valid|IsValid)\b",
    re.I,
)


def _resolve_meta_dir() -> Path:
    env_meta = os.environ.get("RILL_META_DIR")
    if env_meta:
        p = Path(env_meta)
        p.mkdir(parents=True, exist_ok=True)
        return p
    env_parent = os.environ.get("RILL_PARENT_SESSION") or os.environ.get("FREEHAND_SESSION")
    if env_parent:
        p = Path(env_parent) / "rill_meta"
        p.mkdir(parents=True, exist_ok=True)
        return p
    p = Path(tempfile.gettempdir()) / "rill_meta"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _resolve_session_dir() -> Path:
    env_parent = os.environ.get("RILL_PARENT_SESSION") or os.environ.get("FREEHAND_SESSION")
    if env_parent:
        return Path(env_parent)
    p = Path(tempfile.gettempdir()) / "rill_tools_session"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _resolve_ledger_path() -> Path:
    if os.environ.get("RILL_LEDGER_FILE"):
        return Path(os.environ["RILL_LEDGER_FILE"])
    return _resolve_meta_dir() / "ledger.json"


def _resolve_budget_path() -> Path:
    if os.environ.get("RILL_BUDGET_FILE"):
        return Path(os.environ["RILL_BUDGET_FILE"])
    return _resolve_meta_dir() / "budget.json"


def _surface_cache_path(target_dir: Path, focus_subdir: str | None) -> Path:
    key = hashlib.sha256(f"{target_dir.resolve()}::{focus_subdir or ''}".encode("utf-8")).hexdigest()[:12]
    cache_dir = _resolve_meta_dir() / "surface_maps"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"map_{key}.json"


def _load_or_build_map(
    target_dir: Path,
    *,
    focus_subdir: str | None = None,
    max_shard_files: int = 16,
    max_shards: int = 16,
    refresh: bool = False,
) -> tuple[dict[str, Any], Path]:
    cache_path = _surface_cache_path(target_dir, focus_subdir)
    if not refresh and cache_path.is_file():
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "top_shards" in data:
                return data, cache_path
        except (OSError, json.JSONDecodeError):
            pass
    data = build_surface_map(
        target_dir,
        focus_subdir=focus_subdir,
        max_shard_files=max_shard_files,
        max_shards=max_shards,
    )
    cache_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return data, cache_path


def find_symbol_callers(
    target_dir: Path,
    symbol: str,
    *,
    max_hits: int = 20,
    context_lines: int = 4,
    include_tests: bool = False,
) -> dict[str, Any]:
    """0-token cross-file definition, call-site, and guard-context extractor for any codebase."""
    root = Path(target_dir).resolve()
    sym = symbol.strip()
    if not sym:
        raise ValueError("symbol must be non-empty")

    esc = re.escape(sym)
    # Match bare identifier or qualified member reference (e.g. Foo::Bar or obj.bar)
    word_pat = re.compile(rf"(?<![A-Za-z0-9_]){esc}(?![A-Za-z0-9_])")
    # Heuristic definition patterns across C/C++, Python, Go, Rust, JS/TS, Java
    def_pat = re.compile(
        rf"^\s*(?:"
        rf"(?:def|async\s+def|func|fn|function|class|struct|enum|interface|type)\s+{esc}\b"
        rf"|(?:[\w:<>&*\[\]]+\s+)+(?:[\w:]+::)?{esc}\s*\([^;]*\)\s*(?:const\s*)?(?:noexcept\s*)?(?:override\s*)?(?:\{{|$)"
        rf")"
    )
    call_pat = re.compile(rf"(?<![A-Za-z0-9_]){esc}\s*(?:<[^()]*>)?\s*\(")

    definitions: list[dict[str, Any]] = []
    callers: list[dict[str, Any]] = []
    references: list[dict[str, Any]] = []
    files_scanned = 0

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if include_tests:
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d.lower() not in {".git", "node_modules", "__pycache__", "build", "dist", "out", "target"})
        else:
            dirnames[:] = sorted(
                d for d in dirnames
                if not d.startswith(".")
                and d.lower() not in SKIP_DIR_NAMES
                and not d.lower().endswith("test")
                and not d.lower().endswith("tests")
            )
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            if p.suffix.lower() not in SOURCE_EXTS:
                continue
            try:
                rel_parts = p.relative_to(root).parts
            except ValueError:
                continue
            if not include_tests and _is_skipped_path(rel_parts):
                continue
            files_scanned += 1
            try:
                raw = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if sym not in raw:
                continue

            rel = Path(*rel_parts).as_posix()
            lines = raw.splitlines()
            for idx, line in enumerate(lines):
                if not word_pat.search(line):
                    continue
                stripped = line.strip()
                if stripped.startswith(("//", "/*", "*", "#")):
                    continue
                lineno = idx + 1
                lo = max(0, idx - context_lines)
                hi = min(len(lines), idx + context_lines + 1)
                snippet_lines = [f"{ln:>5}: {lines[ln - 1]}" for ln in range(lo + 1, hi + 1)]
                ctx_text = "\n".join(lines[lo:hi])
                guards = sorted({m.group(0).lower() for m in GUARD_PAT.finditer(ctx_text)})[:8]

                entry = {
                    "file": rel,
                    "line": lineno,
                    "code": stripped[:220],
                    "guards_nearby": guards,
                    "snippet": "\n".join(snippet_lines),
                }
                if def_pat.search(line) and not stripped.endswith(";"):
                    if len(definitions) < max(6, max_hits // 2):
                        definitions.append(entry)
                elif call_pat.search(line):
                    if len(callers) < max_hits:
                        callers.append(entry)
                else:
                    if len(references) < max(6, max_hits // 2):
                        references.append(entry)

    return {
        "symbol": sym,
        "files_scanned": files_scanned,
        "definitions": definitions,
        "callers": callers,
        "other_references": references[:6],
    }


_NOISE_COMMIT_RE = re.compile(
    r"\b(format|clang-format|lint|style|codestyle|whitespace|indent|typo|comment|merge|revert|copyright|license|rename|move)\b",
    re.I,
)
_FUNC_HEADER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:async\s+)?def\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*\("),
    re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?(?:fn|func|function)\s+(?:\([^)]*\)\s*)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*[<\(]"),
    re.compile(
        r"^\s*(?:(?:static|inline|virtual|explicit|constexpr|extern|override|final|public|private|protected|synchronized)\s+)*"
        r"(?:[\w:<>&*\[\]]+\s+)+(?:[\w:]+::)?(?P<name>~?[A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*$"
    ),
)
_CTRL_KEYWORDS = frozenset({"if", "for", "while", "switch", "catch", "return", "sizeof", "else", "do", "case"})


def _find_enclosing_function(lines: list[str], target_line: int) -> tuple[str, int | None, str]:
    """Heuristically locate the enclosing function name and header line above `target_line` (1-based)."""
    idx = min(max(0, target_line - 1), len(lines) - 1) if lines else 0
    for i in range(idx, max(-1, idx - 260), -1):
        raw = lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith(("//", "/*", "*", "#")):
            continue
        if stripped.endswith(";"):
            continue
        for pat in _FUNC_HEADER_PATTERNS:
            m = pat.search(raw)
            if m:
                name = m.group("name")
                if name in _CTRL_KEYWORDS:
                    continue
                # For C/C++ style signatures without leading keyword, require '{' on this or next 4 lines
                if pat is _FUNC_HEADER_PATTERNS[-1]:
                    look = "\n".join(lines[i : min(len(lines), i + 5)])
                    if "{" not in look:
                        continue
                return name, i + 1, stripped[:200]
    return "", None, ""


def _run_offline_git(root: Path, git_args: list[str], *, timeout_s: float = 15.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *git_args],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=timeout_s,
            check=False,
        )
        return proc.returncode, proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def _git_provenance_for_line(root: Path, rel_path: str, line: int) -> dict[str, Any]:
    """Collect offline git blame (-w -C -C) and non-merge git log -L history for `rel_path:line`."""
    rc_top, out_top = _run_offline_git(root, ["rev-parse", "--is-inside-work-tree"], timeout_s=5.0)
    if rc_top != 0 or out_top.strip().lower() != "true":
        return {"is_git_repo": False}

    # 1. Blame ignoring whitespace and tracking code moves/copies across files
    blame_sha = ""
    blame_author = ""
    blame_summary = ""
    blame_orig_file = rel_path
    rc_b, out_b = _run_offline_git(
        root,
        ["blame", "-w", "-C", "-C", "--porcelain", "-L", f"{line},{line}", "HEAD", "--", rel_path],
        timeout_s=15.0,
    )
    if rc_b == 0 and out_b.strip():
        blines = out_b.splitlines()
        first_toks = blines[0].split()
        if first_toks and re.fullmatch(r"[0-9a-f]{40}", first_toks[0]):
            blame_sha = first_toks[0]
        for bl in blines[1:]:
            if bl.startswith("author "):
                blame_author = bl[7:].strip()
            elif bl.startswith("summary "):
                blame_summary = bl[8:].strip()
            elif bl.startswith("filename "):
                blame_orig_file = bl[9:].strip()

    # 2. Non-merge line history (-L) so agent can penetrate style/refactor commits to the introducing feature commit
    history: list[dict[str, Any]] = []
    rc_l, out_l = _run_offline_git(
        root,
        [
            "log",
            "--no-merges",
            "--no-patch",
            "--date=short",
            "--format=%H%x1f%ad%x1f%an%x1f%s",
            "-n",
            "8",
            f"-L{line},{line}:{rel_path}",
            "HEAD",
        ],
        timeout_s=15.0,
    )
    if rc_l == 0 and out_l.strip():
        seen_shas: set[str] = set()
        for raw_ln in out_l.splitlines():
            if "\x1f" not in raw_ln:
                continue
            parts = raw_ln.split("\x1f", 3)
            if len(parts) != 4:
                continue
            sha, date_s, author, subject = parts
            if not re.fullmatch(r"[0-9a-f]{40}", sha) or sha in seen_shas:
                continue
            seen_shas.add(sha)
            history.append({
                "sha": sha,
                "date": date_s,
                "author": author[:60],
                "subject": subject[:160],
                "likely_noise": bool(_NOISE_COMMIT_RE.search(subject)),
            })

    # Suggest oldest non-noise commit in line history as prime introducing-commit candidate (or blame_sha fallback)
    non_noise = [h for h in history if not h["likely_noise"]]
    recommended_sha = non_noise[-1]["sha"] if non_noise else (history[-1]["sha"] if history else blame_sha)
    return {
        "is_git_repo": True,
        "blame_w_cc": {
            "sha": blame_sha,
            "author": blame_author,
            "summary": blame_summary,
            "orig_file": blame_orig_file,
            "likely_noise": bool(_NOISE_COMMIT_RE.search(blame_summary)) if blame_summary else False,
        },
        "line_history_no_merges": history,
        "recommended_introducing_commit": recommended_sha,
    }


def trace_location(
    target_dir: Path,
    file_path: str,
    line: int,
    *,
    radius: int = 30,
    max_callers: int = 10,
) -> dict[str, Any]:
    """0-token surgical tracer: enclosing function window + cross-file callers/guards + offline git provenance."""
    root = Path(target_dir).resolve()
    rel = file_path.strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    fp = (root / rel).resolve()
    try:
        rel_clean = fp.relative_to(root).as_posix()
    except ValueError as exc:
        raise ValueError(f"path escapes target directory: {file_path!r}") from exc
    if not fp.is_file():
        raise FileNotFoundError(f"file not found: {rel_clean}")

    raw = fp.read_text(encoding="utf-8", errors="replace")
    lines = raw.splitlines()
    total = len(lines)
    ln = max(1, min(int(line), max(1, total)))

    func_name, func_line, func_sig = _find_enclosing_function(lines, ln)
    lo = max(1, ln - max(5, int(radius)))
    hi = min(total, ln + max(5, int(radius)))
    window_lines = [
        f"{'>>' if i == ln else '  '}{i:5d}: {lines[i - 1]}"
        for i in range(lo, hi + 1)
    ]
    window_text = "\n".join(window_lines)
    local_guards = sorted({m.group(0).lower() for m in GUARD_PAT.finditer("\n".join(lines[lo - 1 : hi]))})[:12]

    caller_info: dict[str, Any] = {"symbol": func_name, "definitions": [], "callers": [], "files_scanned": 0}
    if func_name:
        caller_info = find_symbol_callers(root, func_name, max_hits=max_callers, context_lines=4)

    git_info = _git_provenance_for_line(root, rel_clean, ln)
    return {
        "file": rel_clean,
        "line": ln,
        "total_lines": total,
        "enclosing_function": {
            "name": func_name,
            "header_line": func_line,
            "signature": func_sig,
        },
        "local_guards": local_guards,
        "window_range": f"{lo}-{hi}",
        "window": window_text,
        "callers_summary": {
            "symbol": caller_info.get("symbol"),
            "files_scanned": caller_info.get("files_scanned", 0),
            "caller_count": len(caller_info.get("callers") or []),
            "callers": (caller_info.get("callers") or [])[:max_callers],
        },
        "git_provenance": git_info,
    }


def _cmd_map(args: argparse.Namespace) -> int:
    target = Path(args.dir).resolve()
    if not target.is_dir():
        print(f"error: directory not found: {args.dir}", file=sys.stderr)
        return 2
    data, _ = _load_or_build_map(
        target,
        focus_subdir=args.focus,
        max_shard_files=args.max_files,
        max_shards=args.max_shards,
        refresh=args.refresh,
    )
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0

    print(render_compact_radar(data, max_shards_shown=args.max_shards))
    hot = (data.get("top_hot_files") or [])[: args.top_files]
    if hot:
        print("\nTop Hotspot Files:")
        for f in hot:
            sigs = ",".join(f"{k}={v}" for k, v in sorted((f.get("signals") or {}).items()))
            print(f"  - {f['path']} ({f['lines']}L, heat={f['score']}, {sigs or 'low'})")
    return 0


def _scope_shard_key(target: Path, shard_id: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", target.name.strip())[:40].strip("_") or "repo"
    return f"{slug}:{shard_id}"


def _cmd_scan(args: argparse.Namespace) -> int:
    target = Path(args.dir).resolve()
    if not target.is_dir():
        print(f"error: directory not found: {args.dir}", file=sys.stderr)
        return 2

    data, _ = _load_or_build_map(
        target,
        focus_subdir=args.focus,
        max_shard_files=args.max_files,
        max_shards=max(16, args.shards),
        refresh=args.refresh,
    )
    all_shards = data.get("top_shards") or []
    if not all_shards:
        print(json.dumps({"ok": True, "scanned": 0, "message": "No auditable source files found"}, indent=2))
        return 0

    if args.shard_ids:
        wanted = {s.strip().upper() for s in args.shard_ids.split(",") if s.strip()}
        selected = [sh for sh in all_shards if str(sh.get("shard_id", "")).upper() in wanted]
    else:
        # Skip shards already recorded as covered for THIS repo scope unless --force is given
        ledger = PersistentProjectLedger(_resolve_ledger_path())
        covered = set(ledger.load().get("covered_shards") or []) if not args.force else set()
        selected = [
            sh for sh in all_shards
            if _scope_shard_key(target, sh["shard_id"]) not in covered and sh["shard_id"] not in covered
        ][: args.shards]
        if not selected:
            selected = all_shards[: args.shards]

    extra_goal = f"\nAdditional focus: {args.goal.strip()}" if args.goal.strip() else ""
    tasks = []
    for sh in selected:
        scoped_id = _scope_shard_key(target, sh["shard_id"])
        tasks.append({
            "role": "scan",
            "shard_id": scoped_id,
            "files": sh["files"],
            "max_turns": args.max_turns,
            "reasoning_effort": args.effort,
            "enable_verifier": False,
            "goal": (
                f"Defensive security audit of shard {scoped_id} (`{sh['dir']}`). "
                "Inspect the listed files for genuine security vulnerabilities: memory corruption "
                "(buffer/stack/heap overflow, OOB read/write, UAF, double-free, integer overflow in alloc/copy, "
                "null deref), authorization/authentication bypass (CWE-862), injection (command/SQL/path traversal), "
                "or dangerous race/lifetime bugs. Report exact `file_path`, `trigger_line`, `function`, `cwe`, "
                "and root cause. Place strongly confirmed issues in `verified`, promising leads requiring "
                "cross-file caller/guard verification in `hypotheses`, and clearly guarded false positives in `refuted`."
                f"{extra_goal}"
            ),
        })

    provider = os.environ.get("RILL_SUBAGENT_PROVIDER") or args.provider or "deepseek"
    model = os.environ.get("RILL_SUBAGENT_MODEL") or args.model or None
    depth = int(os.environ.get("RILL_DEPTH") or "0")
    max_depth = int(os.environ.get("RILL_MAX_DEPTH") or "1")
    max_conc = int(os.environ.get("RILL_MAX_CONCURRENCY") or "3")

    results = spawn_subagent_batch(
        tasks,
        workdir=target,
        parent_session_dir=_resolve_session_dir(),
        provider_preset=provider,
        model=model,
        current_depth=depth,
        max_depth=max_depth,
        max_concurrency=max_conc,
        budget_path=_resolve_budget_path(),
        ledger_path=_resolve_ledger_path(),
    )

    compact = []
    for r in results:
        compact.append({
            "ok": r.get("ok"),
            "blocked": r.get("blocked", False),
            "reason": r.get("reason"),
            "sub_id": r.get("sub_id"),
            "shard_id": r.get("shard_id"),
            "status": r.get("status"),
            "turns": r.get("turns"),
            "cost_usd": r.get("cost_usd"),
            "verified": r.get("verified") or [],
            "hypotheses": r.get("hypotheses") or [],
            "refuted_count": len(r.get("refuted") or []),
            "summary": str(r.get("summary") or "")[:300],
        })
    budget_stats = SharedBudgetPool(_resolve_budget_path()).stats()
    print(json.dumps({"scanned_shards": len(compact), "results": compact, "budget": budget_stats}, indent=2, ensure_ascii=False))
    return 0


def _parse_target_spec(raw: str) -> tuple[str, int]:
    s = raw.strip()
    if ":" not in s:
        return s.replace("\\", "/"), 1
    fp, ln_s = s.rsplit(":", 1)
    try:
        ln = max(1, int(ln_s))
    except ValueError:
        ln = 1
    return fp.replace("\\", "/").lstrip("./"), ln


def _cmd_verify(args: argparse.Namespace) -> int:
    target = Path(args.dir).resolve()
    if not target.is_dir():
        print(f"error: directory not found: {args.dir}", file=sys.stderr)
        return 2

    provider = os.environ.get("RILL_SUBAGENT_PROVIDER") or args.provider or "deepseek"
    model = os.environ.get("RILL_SUBAGENT_MODEL") or args.model or None
    depth = int(os.environ.get("RILL_DEPTH") or "0")
    max_depth = int(os.environ.get("RILL_MAX_DEPTH") or "1")
    max_conc = int(os.environ.get("RILL_MAX_CONCURRENCY") or "3")
    is_git = (target / ".git").exists()

    candidates: list[dict[str, Any]] = []
    if args.target:
        fp, ln = _parse_target_spec(args.target)
        candidates.append({
            "file_path": fp,
            "trigger_line": ln,
            "cwe": args.cwe or "",
            "function": "",
            "summary": args.goal.strip() or f"Verify suspected vulnerability at {fp}:{ln}",
            "next_check": "Check callers, input bounds, locks, and preconditions",
        })
    else:
        ledger = PersistentProjectLedger(_resolve_ledger_path())
        ldg_data = ledger.load()
        # Exclude locations already refuted in earlier waves/runs so long campaigns never re-verify refuted leads
        refuted_locs = {
            str(r.get("location") or "").strip().lstrip("./").replace("\\", "/")
            for r in (ldg_data.get("refuted") or [])
            if isinstance(r, dict)
        }
        filtered_data = {
            "verified": [
                v for v in (ldg_data.get("verified") or [])
                if isinstance(v, dict)
                and f"{str(v.get('file_path') or '').strip().lstrip('./').replace(chr(92), '/')}:{v.get('trigger_line')}" not in refuted_locs
            ],
            "hypotheses": [
                h for h in (ldg_data.get("hypotheses") or [])
                if isinstance(h, dict)
                and f"{str(h.get('file_path') or '').strip().lstrip('./').replace(chr(92), '/')}:{h.get('trigger_line')}" not in refuted_locs
            ],
        }
        candidates = triage_ledger_candidates(
            filtered_data,
            target,
            max_candidates=args.top,
            max_per_file=args.max_per_file,
        )

    if not candidates:
        print(json.dumps({"verified": [], "refuted": [], "message": "No candidates to verify"}, indent=2))
        return 0

    blame_note = (
        "Run `git blame -l -L <line>,<line> -- <file>` (and check `git show <sha>` to confirm it is the "
        "true introducing commit rather than a formatting/refactor commit)."
        if is_git
        else "Leave `introducing_commit` empty if this directory is not a git repository."
    )
    extra_goal = f"\nAdditional instructions: {args.goal.strip()}" if args.goal.strip() else ""

    verify_tasks = []
    for idx, cand in enumerate(candidates, 1):
        verify_tasks.append({
            "role": "verify",
            "shard_id": f"V{idx:02d}",
            "files": [cand["file_path"]],
            "max_turns": args.max_turns,
            "reasoning_effort": args.effort,
            "enable_verifier": False,
            "goal": (
                f"SKEPTICAL DEEP VERIFICATION for candidate #{idx}:\n"
                f"- Location: `{cand['file_path']}:{cand['trigger_line']}`"
                + (f" in `{cand['function']}`" if cand.get("function") else "")
                + (f" ({cand['cwe']})" if cand.get("cwe") else "")
                + f"\n- Hypothesis: {cand['summary']}\n"
                f"- Next check: {cand.get('next_check') or 'Trace callers and verify guards'}\n\n"
                "Prove or refute with zero false positives:\n"
                "1. Inspect the full function and trace callers (`python -m rill.packs.security.tools callers . <symbol>` works fast) "
                "to confirm whether untrusted/invalid input can actually reach the sink without an upstream check, "
                "sanitizer, lock, or permission gate.\n"
                "2. If guarded or unreachable, place it in `refuted` and leave `verified` EMPTY.\n"
                "3. If genuine and reachable, confirm the exact single trigger line and CWE-xxx. "
                f"{blame_note}{extra_goal}"
            ),
        })

    results = spawn_subagent_batch(
        verify_tasks,
        workdir=target,
        parent_session_dir=_resolve_session_dir(),
        provider_preset=provider,
        model=model,
        current_depth=depth,
        max_depth=max_depth,
        max_concurrency=max_conc,
        budget_path=_resolve_budget_path(),
        ledger_path=_resolve_ledger_path(),
    )

    verified_out: list[dict[str, Any]] = []
    refuted_out: list[dict[str, Any]] = []
    errors_out: list[str] = []
    for r in results:
        if not r.get("ok") and (r.get("error") or r.get("reason")):
            errors_out.append(str(r.get("error") or r.get("reason")))
        for vf in (r.get("verified") or []):
            if not isinstance(vf, dict):
                continue
            fp = str(vf.get("file_path") or "").strip().lstrip("./").replace("\\", "/")
            try:
                ln = int(vf.get("trigger_line") or 0)
            except (TypeError, ValueError):
                ln = 0
            commit = ""
            if is_git and fp and ln > 0 and (target / fp).is_file():
                commit = _verify_git_commit(target, str(vf.get("introducing_commit") or ""))
                if not commit:
                    commit = _resolve_blame_commit(target, fp, ln)
            verified_out.append({
                "file_path": fp,
                "trigger_line": ln,
                "cwe": _norm_cwe(vf.get("cwe")),
                "function": str(vf.get("function") or ""),
                "introducing_commit": commit,
                "root_cause": str(vf.get("root_cause") or "")[:350],
                "confidence": str(vf.get("confidence") or "high").lower(),
                "sub_id": r.get("sub_id"),
            })
        for rf in (r.get("refuted") or []):
            if isinstance(rf, dict):
                refuted_out.append(rf)

    budget_stats = SharedBudgetPool(_resolve_budget_path()).stats()
    print(
        json.dumps(
            {
                "candidates_checked": len(candidates),
                "verified": verified_out,
                "refuted": refuted_out,
                **({"errors": errors_out} if errors_out else {}),
                "budget": budget_stats,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def _cmd_callers(args: argparse.Namespace) -> int:
    target = Path(args.dir).resolve()
    if not target.is_dir():
        print(f"error: directory not found: {args.dir}", file=sys.stderr)
        return 2
    res = find_symbol_callers(
        target,
        args.symbol,
        max_hits=args.max_hits,
        context_lines=args.context,
        include_tests=args.include_tests,
    )
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    print(
        f"Symbol `{res['symbol']}` across {res['files_scanned']} source files: "
        f"{len(res['definitions'])} definition(s), {len(res['callers'])} call site(s)"
    )
    if res["definitions"]:
        print("\n=== DEFINITIONS ===")
        for d in res["definitions"]:
            print(f"[{d['file']}:{d['line']}] guards={d['guards_nearby']}")
            print(d["snippet"])
            print("---")
    if res["callers"]:
        print("\n=== CALLERS ===")
        for c in res["callers"]:
            print(f"[{c['file']}:{c['line']}] guards={c['guards_nearby']}")
            print(c["snippet"])
            print("---")
    if not res["definitions"] and not res["callers"] and res["other_references"]:
        print("\n=== REFERENCES ===")
        for r in res["other_references"]:
            print(f"[{r['file']}:{r['line']}] {r['code']}")
    return 0


def _cmd_trace(args: argparse.Namespace) -> int:
    target = Path(args.dir).resolve()
    if not target.is_dir():
        print(f"error: directory not found: {args.dir}", file=sys.stderr)
        return 2
    fp, ln = _parse_target_spec(args.target)
    try:
        res = trace_location(target, fp, ln, radius=args.radius, max_callers=args.max_callers)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    fn = res["enclosing_function"]
    print(f"=== TRACE {res['file']}:{res['line']} (total {res['total_lines']}L) ===")
    if fn["name"]:
        print(f"Enclosing function: {fn['name']} (line {fn['header_line']}): {fn['signature']}")
    else:
        print("Enclosing function: (not detected)")
    print(f"Local guards in window ({res['window_range']}): {res['local_guards']}")
    print("\n--- CODE WINDOW ---")
    print(res["window"])

    cs = res["callers_summary"]
    print(f"\n--- CALLERS of `{cs['symbol'] or '(none)'}` ({cs['caller_count']} found across {cs['files_scanned']} files) ---")
    for c in cs["callers"]:
        print(f"[{c['file']}:{c['line']}] guards={c['guards_nearby']}")
        print(c["snippet"])
        print("---")

    gp = res["git_provenance"]
    if gp.get("is_git_repo"):
        bl = gp.get("blame_w_cc") or {}
        print("\n--- GIT PROVENANCE (offline, -w -C -C + --no-merges -L) ---")
        print(f"blame -w -C -C: {bl.get('sha', '')[:12]} ({bl.get('author', '')}) noise={bl.get('likely_noise')} | {bl.get('summary', '')}")
        if gp.get("recommended_introducing_commit"):
            print(f"recommended_introducing_commit: {gp['recommended_introducing_commit']}")
        for h in (gp.get("line_history_no_merges") or []):
            tag = " [noise?]" if h.get("likely_noise") else ""
            print(f"  - {h['sha']} ({h['date']} {h['author']}){tag}: {h['subject']}")
    return 0


def _cmd_ledger(args: argparse.Namespace) -> int:
    ledger = PersistentProjectLedger(_resolve_ledger_path())
    data = ledger.load()
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    summary = {
        "covered_shards": data.get("covered_shards") or [],
        "subagent_runs": len(data.get("subagent_runs") or []),
        "verified_count": len(data.get("verified") or []),
        "hypotheses_count": len(data.get("hypotheses") or []),
        "refuted_count": len(data.get("refuted") or []),
        "verified": (data.get("verified") or [])[:15],
        "top_hypotheses": (data.get("hypotheses") or [])[:15],
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    ap = argparse.ArgumentParser(
        prog="rill.packs.security.tools",
        description="Generic 1-line security audit toolkit for Rill agents",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_map = sub.add_parser("map", help="0-token static attack-surface map & shards")
    p_map.add_argument("dir", nargs="?", default=".", help="Target directory to map")
    p_map.add_argument("--focus", default=None, help="Optional relative subdirectory")
    p_map.add_argument("--max-shards", type=int, default=12)
    p_map.add_argument("--max-files", type=int, default=16, help="Max files per shard")
    p_map.add_argument("--top-files", type=int, default=10, help="Top hot files to show")
    p_map.add_argument("--refresh", action="store_true", help="Ignore cached map")
    p_map.add_argument("--json", action="store_true", help="Output raw JSON")
    p_map.set_defaults(func=_cmd_map)

    p_scan = sub.add_parser("scan", help="Parallel shard scanning via governed sub-agents")
    p_scan.add_argument("dir", nargs="?", default=".", help="Target directory to scan")
    p_scan.add_argument("--focus", default=None, help="Optional relative subdirectory")
    p_scan.add_argument("--shards", type=int, default=3, help="Number of top shards to scan")
    p_scan.add_argument("--shard-ids", default=None, help="Specific shard IDs (comma-separated, e.g. S01,S03)")
    p_scan.add_argument("--max-files", type=int, default=14, help="Max files per shard")
    p_scan.add_argument("--max-turns", type=int, default=10)
    p_scan.add_argument("--effort", default="medium")
    p_scan.add_argument("--goal", default="", help="Optional extra audit focus")
    p_scan.add_argument("--provider", default=None)
    p_scan.add_argument("--model", default=None)
    p_scan.add_argument("--force", action="store_true", help="Rescan shards even if already in ledger")
    p_scan.add_argument("--refresh", action="store_true", help="Rebuild surface map before scanning")
    p_scan.set_defaults(func=_cmd_scan)

    p_ver = sub.add_parser("verify", help="Tier-2 skeptical verification & git blame")
    p_ver.add_argument("dir", nargs="?", default=".", help="Target directory")
    p_ver.add_argument("--top", type=int, default=3, help="Top ledger candidates to verify")
    p_ver.add_argument("--max-per-file", type=int, default=1)
    p_ver.add_argument("--target", default=None, help="Verify a single explicit target (rel/path.cpp:123)")
    p_ver.add_argument("--cwe", default="", help="Optional CWE hint when using --target")
    p_ver.add_argument("--max-turns", type=int, default=10)
    p_ver.add_argument("--effort", default="high")
    p_ver.add_argument("--goal", default="", help="Optional extra verification context")
    p_ver.add_argument("--provider", default=None)
    p_ver.add_argument("--model", default=None)
    p_ver.set_defaults(func=_cmd_verify)

    p_cal = sub.add_parser("callers", help="0-token cross-file definition, callers & guard extractor")
    p_cal.add_argument("dir", help="Target directory")
    p_cal.add_argument("symbol", help="Function or symbol name")
    p_cal.add_argument("--max-hits", type=int, default=16)
    p_cal.add_argument("--context", type=int, default=4, help="Context lines before/after each match")
    p_cal.add_argument("--include-tests", action="store_true")
    p_cal.add_argument("--json", action="store_true")
    p_cal.set_defaults(func=_cmd_callers)

    p_tr = sub.add_parser("trace", help="0-token surgical function/callers/git-provenance tracer for file:line")
    p_tr.add_argument("dir", help="Target directory")
    p_tr.add_argument("target", help="Target location (rel/path.cpp:123)")
    p_tr.add_argument("--radius", type=int, default=30, help="Lines before/after target line")
    p_tr.add_argument("--max-callers", type=int, default=10, help="Max cross-file callers to show")
    p_tr.add_argument("--json", action="store_true")
    p_tr.set_defaults(func=_cmd_trace)

    p_ldg = sub.add_parser("ledger", help="Inspect persistent project ledger")
    p_ldg.add_argument("--json", action="store_true")
    p_ldg.set_defaults(func=_cmd_ledger)

    args = ap.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
