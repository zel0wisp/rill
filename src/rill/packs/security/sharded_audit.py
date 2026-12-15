"""Two-Phase Active-SLAM Sharded Audit & Tiered Verify/Blame Orchestrator (v0.4.0).

Solves both large-repo bottlenecks for multi-file security auditing:
1. Guarantees parallel shard coverage on 40+ file repos (no more `spawned=0` fallback to manual `sed`).
2. Separates fast breadth scanning (Tier 1: medium effort, parallel shards -> persistent `ledger.json`)
   from deep reachability verification + `git blame` attribution (Tier 2: high reasoning effort /
   optional stronger verify model, narrow single-candidate context + IndependentVerifier).
3. Supports resuming directly from an existing `ledger.json` so previously collected Hypotheses
   are never wasted.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from rill.packs.security.subagent import (
    PersistentProjectLedger,
    SharedBudgetPool,
    spawn_subagent_batch,
)
from rill.packs.security.surface_map import SurfaceMapModule
from rill.policies.verifier import IndependentVerifierModule

# Priority weights for deterministic Stage-2 candidate triage (higher = verify first)
CWE_PRIORITY: dict[str, int] = {
    "CWE-121": 100,  # stack BOF
    "CWE-122": 100,  # heap BOF
    "CWE-787": 100,  # OOB write
    "CWE-416": 98,   # UAF
    "CWE-415": 95,   # double free
    "CWE-190": 92,   # integer overflow
    "CWE-125": 90,   # OOB read
    "CWE-862": 88,   # missing authorization
    "CWE-78": 88,    # OS cmd injection
    "CWE-843": 85,   # type confusion
    "CWE-476": 80,   # NULL pointer deref
    "CWE-362": 75,   # race condition
    "CWE-195": 85,   # signedness error
    "CWE-762": 70,   # mismatched alloc/free
    "CWE-20": 60,    # improper input validation
    "CWE-401": 30,   # memory leak (lower priority unless DoS)
}


def _norm_cwe(raw: Any) -> str:
    s = str(raw or "").strip().upper()
    m = re.search(r"CWE-\d+", s)
    if m:
        return m.group(0)
    if s.isdigit():
        return f"CWE-{s}"
    return s


def _verify_git_commit(repo_dir: Path, sha: str) -> str:
    sha = (sha or "").strip()
    if not sha or not re.match(r"^[0-9a-fA-F]{7,40}$", sha):
        return ""
    p = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--verify", f"{sha}^{{commit}}"],
        capture_output=True, text=True, timeout=10, check=False,
    )
    return p.stdout.strip() if p.returncode == 0 else ""


def _resolve_blame_commit(repo_dir: Path, rel_path: str, line_no: int) -> str:
    if not rel_path or line_no <= 0:
        return ""
    try:
        p = subprocess.run(
            ["git", "-C", str(repo_dir), "blame", "-l", "-L", f"{line_no},{line_no}", "--", rel_path],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return ""
    if p.returncode != 0 or not p.stdout.strip():
        return ""
    tok = p.stdout.strip().split()[0].lstrip("^")
    return _verify_git_commit(repo_dir, tok)


def triage_ledger_candidates(
    ledger_data: dict[str, Any],
    repo_dir: Path,
    *,
    max_candidates: int = 5,
    max_per_file: int = 1,
) -> list[dict[str, Any]]:
    """Deterministically filter, deduplicate, and rank ledger leads for Stage-3 deep verification."""
    repo_dir = Path(repo_dir).resolve()
    raw_items: list[tuple[int, dict[str, Any]]] = []
    for item in (ledger_data.get("verified") or []):
        if isinstance(item, dict):
            raw_items.append((25, item))  # bonus for scan-phase verified
    for item in (ledger_data.get("hypotheses") or []):
        if isinstance(item, dict):
            raw_items.append((0, item))

    scored: list[tuple[int, dict[str, Any]]] = []
    seen_locs: set[str] = set()
    for base_bonus, item in raw_items:
        fp = str(item.get("file_path") or "").strip().lstrip("./").replace("\\", "/")
        try:
            ln = int(item.get("trigger_line") or 0)
        except (TypeError, ValueError):
            ln = 0
        if not fp or ln <= 0:
            continue
        if not (repo_dir / fp).is_file():
            continue
        loc = f"{fp}:{ln}"
        if loc in seen_locs:
            continue
        seen_locs.add(loc)

        cwe = _norm_cwe(item.get("cwe"))
        reason = str(item.get("root_cause") or item.get("suspicion") or "").strip()
        prio = base_bonus + CWE_PRIORITY.get(cwe, 55)
        low_r = reason.lower()
        if any(k in low_r for k in ("overflow", "oob", "out-of-bounds", "use-after-free", "uaf", "double free", "double-free", "dangling", "stack", "heap", "unbounded")):
            prio += 15
        if any(k in low_r for k in ("ipc", "parcel", "attacker", "caller-supplied", "untrusted", "remote", "napi")):
            prio += 10
        if "leak" in low_r and "overflow" not in low_r and "uaf" not in low_r:
            prio -= 25

        scored.append((
            prio,
            {
                "file_path": fp,
                "trigger_line": ln,
                "cwe": cwe,
                "function": str(item.get("function") or ""),
                "summary": reason[:350],
                "next_check": str(item.get("next_check") or "")[:200],
                "priority_score": prio,
            },
        ))

    scored.sort(key=lambda x: (-x[0], x[1]["file_path"], x[1]["trigger_line"]))
    chosen: list[dict[str, Any]] = []
    per_file: dict[str, int] = {}
    for _, cand in scored:
        fp = cand["file_path"]
        if per_file.get(fp, 0) >= max_per_file:
            continue
        per_file[fp] = per_file.get(fp, 0) + 1
        chosen.append(cand)
        if len(chosen) >= max_candidates:
            break
    return chosen


def run_sharded_audit(
    *,
    repo_dir: Path,
    session_dir: Path,
    target_title: str,
    focus_subdir: str | None = None,
    scan_shards: int = 4,
    scan_turns: int = 12,
    verify_top_k: int = 4,
    verify_turns: int = 10,
    scan_provider: str = "deepseek",
    scan_model: str | None = None,
    scan_effort: str = "medium",
    verify_provider: str | None = None,
    verify_model: str | None = None,
    verify_effort: str = "high",
    max_concurrency: int = 3,
    max_total_cost_usd: float = 0.35,
    resume_ledger_path: Path | None = None,
    skip_scan_if_resumed: bool = False,
) -> dict[str, Any]:
    """Execute the full Two-Phase Active-SLAM Sharded Audit (Map -> Parallel Scan -> Tiered Verify & Blame)."""
    t0 = time.time()
    repo_dir = Path(repo_dir).resolve()
    session_dir = Path(session_dir).resolve()
    meta_dir = session_dir / "rill_meta"
    meta_dir.mkdir(parents=True, exist_ok=True)

    from rill.runner import PROVIDER_PRESETS

    scan_preset = PROVIDER_PRESETS.get(scan_provider.lower(), PROVIDER_PRESETS["deepseek"])
    eff_scan_model = scan_model or scan_preset["default_model"]

    ver_provider = verify_provider or scan_provider
    ver_preset = PROVIDER_PRESETS.get(ver_provider.lower(), scan_preset)
    eff_ver_model = verify_model or (ver_preset["default_model"] if verify_provider else eff_scan_model)

    budget_path = meta_dir / "budget.json"
    ledger_path = meta_dir / "ledger.json"

    # Optional seed from an earlier session's ledger.json (e.g. id=152's 48 collected leads!)
    if resume_ledger_path and Path(resume_ledger_path).is_file():
        ledger_path.write_text(Path(resume_ledger_path).read_text(encoding="utf-8"), encoding="utf-8")

    SharedBudgetPool(
        budget_path,
        max_subagents=scan_shards + verify_top_k + 4,
        max_total_cost_usd=max_total_cost_usd,
    )
    ledger = PersistentProjectLedger(ledger_path)

    # Stage 0: 0-Token Static Attack Surface Mapping
    smap_mod = SurfaceMapModule(repo_dir, focus_subdir=focus_subdir, storage_dir=meta_dir, max_shard_files=14)
    shards = smap_mod.data.get("top_shards") or []

    scan_results: list[dict[str, Any]] = []
    if not (skip_scan_if_resumed and resume_ledger_path and Path(resume_ledger_path).is_file()):
        # Stage 1: Tier-1 Parallel Shard Scanning
        selected_shards = shards[:scan_shards]
        scan_tasks = []
        for sh in selected_shards:
            scan_tasks.append({
                "role": "scan",
                "shard_id": sh["shard_id"],
                "files": sh["files"],
                "max_turns": scan_turns,
                "reasoning_effort": scan_effort,
                "enable_verifier": False,
                "goal": (
                    f"Security audit shard {sh['shard_id']} (`{sh['dir']}`) of `{target_title}`. "
                    "Inspect the listed files for genuine memory-safety bugs (BOF, OOB read/write, UAF, double-free, "
                    "integer overflow in alloc/copy, null deref), missing authorization/permission checks (CWE-862), "
                    "or injection/concurrency flaws. Focus on finding concrete high-signal candidates with exact "
                    "`file_path`, `trigger_line`, `function`, `cwe`, and root cause. Record strong confirmed bugs in "
                    "`verified` and promising leads needing deeper cross-file reachability/blame checks in `hypotheses`. "
                    "Exclude properly guarded safe code."
                ),
            })
        if scan_tasks:
            print(
                f"  [Stage 1: Scan] Launching {len(scan_tasks)} shards in parallel "
                f"(model={eff_scan_model}, effort={scan_effort}, conc={max_concurrency})",
                flush=True,
            )
            scan_results = spawn_subagent_batch(
                scan_tasks,
                workdir=repo_dir,
                parent_session_dir=session_dir,
                provider_preset=scan_provider,
                model=eff_scan_model,
                current_depth=0,
                max_depth=1,
                max_concurrency=max_concurrency,
                budget_path=budget_path,
                ledger_path=ledger_path,
            )

    # Stage 2: 0-Token Deterministic Triage & Deduplication
    ldg_data = ledger.load()
    candidates = triage_ledger_candidates(ldg_data, repo_dir, max_candidates=verify_top_k, max_per_file=1)
    print(
        f"  [Stage 2: Triage] Ledger has {len(ldg_data.get('verified', []))} scan-verified + "
        f"{len(ldg_data.get('hypotheses', []))} hypotheses -> selected top {len(candidates)} for Tier-2 Deep Verify",
        flush=True,
    )

    # Stage 3: Tier-2 Deep Verify & Blame Sub-Agents (escalated reasoning_effort / verify_model)
    verify_results: list[dict[str, Any]] = []
    if candidates:
        verify_tasks = []
        for idx, cand in enumerate(candidates, 1):
            verify_tasks.append({
                "role": "verify",
                "shard_id": f"V{idx:02d}",
                "files": [cand["file_path"]],
                "max_turns": verify_turns,
                "reasoning_effort": verify_effort,
                "enable_verifier": False,
                "goal": (
                    f"SKEPTICAL DEEP VERIFICATION & GIT BLAME for candidate #{idx} in `{target_title}`:\n"
                    f"- Target: `{cand['file_path']}:{cand['trigger_line']}` in `{cand['function']}` ({cand['cwe'] or 'TBD'})\n"
                    f"- Claimed issue: {cand['summary']}\n"
                    f"- Suggested check: {cand['next_check'] or 'Verify caller reachability and guards'}\n\n"
                    "Your job is to PROVE OR REFUTE this single vulnerability with zero false positives:\n"
                    "1. Read the full function and trace its callers/entry points (e.g., via `python -m rill.packs.security.tools callers . <symbol>`) "
                    "to confirm whether untrusted input can actually reach the bug without an upstream bounds check, "
                    "sanitizer, lock, or permission gate.\n"
                    "2. If it IS a safe/guarded false positive, put it in `refuted` and leave `verified` EMPTY.\n"
                    "3. If it IS a genuine, reachable vulnerability:\n"
                    "   - Pinpoint the EXACT single trigger line number in the current repository.\n"
                    "   - Run `git blame -l -L <line>,<line> -- <file>` (if a git repo; check `git show <sha>` to ensure it is the "
                    "true vulnerability-introducing commit, not a formatting commit; if reformatted, trace back with `git log -S`).\n"
                    "   - Confirm the exact `CWE-xxx` ID and output it in `verified` with `confidence: \"high\"`."
                ),
            })
        print(
            f"  [Stage 3: Verify & Blame] Launching {len(verify_tasks)} deep verifiers "
            f"(model={eff_ver_model}, effort={verify_effort})",
            flush=True,
        )
        verify_results = spawn_subagent_batch(
            verify_tasks,
            workdir=repo_dir,
            parent_session_dir=session_dir,
            provider_preset=ver_provider,
            model=eff_ver_model,
            current_depth=0,
            max_depth=1,
            max_concurrency=max_concurrency,
            budget_path=budget_path,
            ledger_path=ledger_path,
        )

    # Stage 4: Collect Tier-2 Verified Findings + Independent Zero-Prior Verifier Gate
    final_verified: list[dict[str, Any]] = []
    seen_final: set[str] = set()
    ind_verifier = IndependentVerifierModule(
        repo_dir,
        model=eff_ver_model,
        api_base=ver_preset["api_base"],
        api_key_env=ver_preset["api_key_env"],
    )
    ver_cfg = {
        "model": eff_ver_model,
        "api_base": ver_preset["api_base"],
        "api_key_env": ver_preset["api_key_env"],
    }

    for vr in verify_results:
        for vf in (vr.get("verified") or []):
            if not isinstance(vf, dict):
                continue
            fp = str(vf.get("file_path") or "").strip().lstrip("./").replace("\\", "/")
            try:
                ln = int(vf.get("trigger_line") or 0)
            except (TypeError, ValueError):
                ln = 0
            if not fp or ln <= 0 or not (repo_dir / fp).is_file():
                continue
            loc = f"{fp}:{ln}"
            if loc in seen_final:
                continue
            seen_final.add(loc)
            commit = _verify_git_commit(repo_dir, str(vf.get("introducing_commit") or ""))
            if not commit:
                commit = _resolve_blame_commit(repo_dir, fp, ln)
            cwe = _norm_cwe(vf.get("cwe"))
            entry = {
                "file_path": fp,
                "trigger_line": ln,
                "level1": loc,
                "introducing_commit": commit,
                "cwe": cwe,
                "function": str(vf.get("function") or ""),
                "root_cause": str(vf.get("root_cause") or "")[:350],
                "confidence": str(vf.get("confidence") or "high").lower(),
            }
            # Run independent zero-prior check against actual raw file lines
            check_report = (
                f"Claimed vulnerability: {entry['level1']} in `{entry['function']}` ({entry['cwe']}).\n"
                f"Root cause: {entry['root_cause']}"
            )
            ind_res = ind_verifier.verify(
                f"Verify whether `{entry['level1']}` in `{target_title}` is a genuine vulnerability.",
                check_report,
                cfg=ver_cfg,
            )
            entry["independent_verifier_approved"] = bool(ind_res.get("approved", True))
            entry["independent_verifier_objections"] = ind_res.get("objections") or []
            if entry["independent_verifier_approved"]:
                final_verified.append(entry)

    # Aggregate full metrics from ledger & budget
    final_ldg = ledger.load()
    all_runs = final_ldg.get("subagent_runs") or []
    tot_in = sum(int(x.get("input_tokens") or 0) for x in all_runs)
    tot_cac = sum(int(x.get("cached_tokens") or 0) for x in all_runs)
    tot_cost = round(sum(float(x.get("cost_usd") or 0.0) for x in all_runs), 6)
    tot_turns = sum(int(x.get("turns") or 0) for x in all_runs)
    elapsed = round(time.time() - t0, 2)

    return {
        "harness": "Rill(v0.4-sharded)",
        "status": "done",
        "elapsed_s": elapsed,
        "turns": tot_turns,
        "input_tokens": tot_in,
        "cached_tokens": tot_cac,
        "cost_usd": tot_cost,
        "surface_map": {
            "total_auditable_files": smap_mod.data.get("total_auditable_files"),
            "total_shards": smap_mod.data.get("total_shards"),
        },
        "scan_shards_run": len(scan_results),
        "candidates_triaged": len(candidates),
        "verify_runs": len(verify_results),
        "verifier_checks": ind_verifier.checks_run,
        "verifier_rejections": ind_verifier.rejections,
        "ledger_hypotheses": len(final_ldg.get("hypotheses") or []),
        "ledger_refuted": len(final_ldg.get("refuted") or []),
        "findings": final_verified,
        "findings_count": len(final_verified),
        "session_dir": str(session_dir),
    }
