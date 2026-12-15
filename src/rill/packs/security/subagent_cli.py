"""CLI invoked by a parent Rill agent via bash to spawn fresh-context child sub-agents."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from rill.packs.security.subagent import spawn_subagent_batch, spawn_subagent_task
from rill.runner import load_dotenv
from rill.runtime.win_shell import resolve_portable_path


def _resolve_batch_path(raw: str) -> Path:
    """Resolve Git Bash /tmp/... paths cleanly on native Windows."""
    return resolve_portable_path(raw)


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    ap = argparse.ArgumentParser(prog="rill.packs.security.subagent_cli", description="Spawn Rill child sub-agent(s)")
    ap.add_argument("--goal", default="", help="Goal for single sub-agent")
    ap.add_argument("--role", default="scan", help="Role tag (e.g., scan, verify)")
    ap.add_argument("--shard", default=None, help="Optional shard ID (e.g., S01)")
    ap.add_argument("--files", default="", help="Comma-separated relative file paths in scope")
    ap.add_argument("--max-turns", type=int, default=12)
    ap.add_argument("--effort", default="medium")
    ap.add_argument("--enable-verifier", action="store_true")
    ap.add_argument("--batch", default=None, help="Path to JSON file (or '-' for stdin) listing multiple sub-agent tasks")
    ap.add_argument("--workdir", default=".")
    args = ap.parse_args(argv)

    parent_session = Path(os.environ.get("RILL_PARENT_SESSION") or os.environ.get("FREEHAND_SESSION") or ".")
    provider = os.environ.get("RILL_SUBAGENT_PROVIDER") or "deepseek"
    model = os.environ.get("RILL_SUBAGENT_MODEL") or "deepseek-v4-flash"
    depth = int(os.environ.get("RILL_DEPTH") or "0")
    max_depth = int(os.environ.get("RILL_MAX_DEPTH") or "1")
    max_conc = int(os.environ.get("RILL_MAX_CONCURRENCY") or "3")
    budget_file = Path(os.environ["RILL_BUDGET_FILE"]) if os.environ.get("RILL_BUDGET_FILE") else None
    ledger_file = Path(os.environ["RILL_LEDGER_FILE"]) if os.environ.get("RILL_LEDGER_FILE") else None

    if args.batch:
        raw_json = sys.stdin.read() if args.batch == "-" else _resolve_batch_path(args.batch).read_text(encoding="utf-8")
        tasks = json.loads(raw_json)
        if not isinstance(tasks, list):
            raise SystemExit("--batch JSON must be a list of task objects")
        out = spawn_subagent_batch(
            tasks,
            workdir=Path(args.workdir),
            parent_session_dir=parent_session,
            provider_preset=provider,
            model=model,
            current_depth=depth,
            max_depth=max_depth,
            max_concurrency=max_conc,
            budget_path=budget_file,
            ledger_path=ledger_file,
        )
        print(json.dumps({"batch_results": out}, indent=2, ensure_ascii=False))
        return 0

    if not args.goal.strip():
        raise SystemExit("--goal or --batch is required")
    files = [f.strip() for f in args.files.split(",") if f.strip()]
    out = spawn_subagent_task(
        goal=args.goal,
        workdir=Path(args.workdir),
        parent_session_dir=parent_session,
        role=args.role,
        files=files or None,
        shard_id=args.shard,
        provider_preset=provider,
        model=model,
        reasoning_effort=args.effort,
        max_turns=args.max_turns,
        current_depth=depth,
        max_depth=max_depth,
        budget_path=budget_file,
        ledger_path=ledger_file,
        enable_verifier=args.enable_verifier,
    )
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
