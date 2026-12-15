"""Read-only, offline checks for saved Rill results. No runtime or provider imports."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from typing import Any


def _invalid_number(value: str) -> None:
    raise ValueError(f"invalid JSON number {value}")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=_invalid_number)


def _object(path: Path) -> dict[str, Any]:
    data = _read_json(path)
    if not isinstance(data, dict):
        raise ValueError(f"expected a JSON object in {path}")
    return data


def _amount(value: Any) -> float | int | None:
    if type(value) is int and value >= 0:
        return value
    if type(value) is float and math.isfinite(value) and value >= 0:
        return value
    return None


def run_summary(record: dict[str, Any]) -> dict[str, Any]:
    """Report only what can be inferred from a session meta file or campaign summary."""
    status = record.get("status")
    if not isinstance(status, str) or not status.strip():
        raise ValueError("missing run status")
    campaign = "waves_run" in record
    cost = _amount(record.get("total_cost_usd" if campaign else "cost_usd"))
    known = record.get("cost_known") if not campaign else None
    return {
        "execution_status": status,
        "model_declared_complete": status == "completed_by_model" if campaign else None,
        "cost": {
            "scope": "campaign_recorded" if campaign else "session_parent",
            "recorded_usd": cost,
            "pricing_known": known if type(known) is bool and cost is not None else None,
        },
    }


def continuity(metrics: dict[str, Any]) -> dict[str, Any]:
    """Older reports use 1.0 for an empty sample. Keep that distinct from full retention."""
    memory = metrics.get("memory_persistence")
    if not isinstance(memory, dict):
        raise ValueError("missing memory_persistence object")
    count = memory.get("ledger_planted_hits")
    if count is None:
        return {"sample_size": None, "rate": None}
    if type(count) is not int or count < 0:
        raise ValueError("invalid continuity sample size")
    rate = _amount(memory.get("lead_to_report_continuity"))
    if count and (rate is None or rate > 1):
        raise ValueError("invalid continuity rate")
    return {"sample_size": count, "rate": rate if count else None}


def review_counts(journal: Path) -> dict[str, Any]:
    """Count verifier_check events. Legacy events (without explicit `status`) never promote approved=true to passed."""
    counts: dict[str, Any] = {"rejected": 0, "unconfirmed": 0, "unreadable_lines": 0}
    explicit_statuses: dict[str, int] = {}
    with journal.open("rb") as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                counts["unreadable_lines"] += 1
                continue
            if not isinstance(event, dict):
                counts["unreadable_lines"] += 1
            elif event.get("kind") == "verifier_check":
                status = event.get("status")
                if isinstance(status, str) and status in {"passed", "failed", "not_run", "error"}:
                    explicit_statuses[status] = explicit_statuses.get(status, 0) + 1
                    if status == "failed":
                        counts["rejected"] += 1
                    elif status == "passed":
                        counts["passed"] = int(counts.get("passed", 0)) + 1
                    else:
                        counts["unconfirmed"] += 1
                else:
                    key = "rejected" if event.get("approved") is False else "unconfirmed"
                    counts[key] += 1
    if explicit_statuses:
        counts["by_status"] = explicit_statuses
    return counts


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def check_artifact(root: Path, name: str, kind: str, expected: str | None = None) -> dict[str, str]:
    """Check a file in a stationary workspace. Do not copy contents into the report."""
    result = {"path": name, "check": kind}
    if kind not in {"file", "json", "sha256"}:
        raise ValueError("unsupported artifact check")
    relative = Path(name)
    if relative.anchor or ".." in relative.parts:
        return {**result, "result": "outside_workspace"}
    try:
        path = (root / relative).resolve(strict=True)
        if not path.is_relative_to(root):
            return {**result, "result": "outside_workspace"}
        if not path.is_file():
            return {**result, "result": "not_file"}
        if not path.stat().st_size:
            return {**result, "result": "empty"}
        if kind == "json":
            try:
                _read_json(path)
            except (ValueError, RecursionError):
                return {**result, "result": "invalid_json"}
        elif kind == "sha256" and _digest(path) != expected:
            return {**result, "result": "digest_mismatch"}
    except FileNotFoundError:
        return {**result, "result": "missing"}
    except (OSError, RuntimeError, ValueError):
        return {**result, "result": "unreadable"}
    return {**result, "result": "passed"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path, help="session .state/meta.json or campaign_summary.json")
    parser.add_argument("--metrics", type=Path, help="optional saved metrics with memory_persistence")
    parser.add_argument("--journal", type=Path, help="optional session log/journal.jsonl")
    parser.add_argument("--workspace", type=Path, help="root of the completed workspace")
    parser.add_argument("--require-file", action="append", default=[], metavar="PATH",
                        help="require a nonempty regular file")
    parser.add_argument("--require-json", action="append", default=[], metavar="PATH",
                        help="require a parseable JSON file")
    parser.add_argument("--sha256", action="append", nargs=2, default=[], metavar=("PATH", "HEX"),
                        help="check exact bytes against an independently supplied digest")
    args = parser.parse_args(argv)
    checks: list[tuple[str, str, str | None]] = [(name, "file", None) for name in args.require_file]
    checks.extend((name, "json", None) for name in args.require_json)
    for name, digest in args.sha256:
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest.lower()):
            parser.error("SHA-256 must contain exactly 64 hex digits")
        checks.append((name, "sha256", digest.lower()))
    if checks and args.workspace is None:
        parser.error("artifact checks require --workspace")
    try:
        report = run_summary(_object(args.record))
        if args.journal is not None:
            report["review_events"] = review_counts(args.journal)
        if args.metrics is not None:
            report["continuity"] = continuity(_object(args.metrics))
        results = []
        if checks:
            root = args.workspace.resolve(strict=True)
            if not root.is_dir():
                parser.error("--workspace must be a directory")
            results = [check_artifact(root, *check) for check in checks]
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))

    failed = any(item["result"] != "passed" for item in results)
    report["artifact_checks"] = {
        "status": "failed" if failed else "passed" if results else "not_checked",
        "items": results,
    }
    print(json.dumps(report, indent=2, allow_nan=False))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
