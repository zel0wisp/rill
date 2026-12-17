"""Three-state run outcome separation (L1 mechanism).

Strictly separates:
  1. `stop_reason`         : Why the execution loop terminated.
  2. `model_claim`         : What the model declared (`completed | handoff | blocked | needs_clarification | none`).
  3. `acceptance`          : Independent objective check of user-specified deliverables (`passed | failed | not_run | error | needs_human`).

Pure Q&A / analysis tasks with no declared file deliverables return `needs_human` (or `not_run`)
rather than falsely forcing file writes.
"""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class AcceptanceCheck:
    """One public, user-declared deliverable check (never reads hidden benchmark answers)."""

    check_id: str
    kind: str  # "file_nonempty" | "json_valid" | "json_schema" | "junit_passed" | "human_review"
    path: str | None = None
    required_keys: tuple[str, ...] = ()
    min_bytes: int = 1
    nonempty_list_keys: tuple[str, ...] = ()
    description: str = ""
    min_items: int = 0


@dataclass
class AcceptanceResult:
    status: str  # "passed" | "failed" | "not_run" | "error" | "needs_human"
    checks: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RunOutcome:
    stop_reason: str
    model_claim: str
    acceptance: AcceptanceResult

    def to_dict(self) -> dict[str, Any]:
        return {
            "stop_reason": self.stop_reason,
            "model_claim": self.model_claim,
            "acceptance": self.acceptance.to_dict(),
        }


def _check_junit(target: Path, required: tuple[str, ...]) -> tuple[bool, str]:
    """Read an existing JUnit report. Never execute commands from a task or report."""
    try:
        root = ET.parse(target).getroot()
        if root.tag not in ("testsuite", "testsuites"):
            return False, "expected JUnit testsuite or testsuites"
        suites = [s for s in root.iter() if s.tag in ("testsuite", "testsuites")]
        if any(int(s.get(key, "0")) != 0 for s in suites for key in ("errors", "failures", "skipped")):
            return False, "JUnit reports failed, errored or skipped tests"
        cases = list(root.iter("testcase"))
        if not cases or any(not (c.get("name") or "").strip() for c in cases):
            return False, "expected named JUnit test cases"
        if any(t.tag in ("failure", "error", "skipped") for t in root.iter()):
            return False, "JUnit contains failed, errored or skipped tests"
        if any("tests" in s.attrib and int(s.attrib["tests"]) != sum(1 for _ in s.iter("testcase"))
               for s in suites):
            return False, "JUnit test count differs from recorded cases"
        names = {c.attrib["name"] for c in cases}
        missing = [name for name in required if name not in names]
        if missing:
            return False, f"missing JUnit test cases: {missing}"
        return True, f"{len(cases)} JUnit cases passed"
    except (ET.ParseError, OSError, ValueError, LookupError) as exc:
        return False, f"invalid JUnit XML: {exc}"


def evaluate_deliverables(workspace: Path, checks: list[AcceptanceCheck] | None) -> AcceptanceResult:
    """Evaluate public user-specified deliverable criteria objectively against workspace state."""
    if not checks:
        return AcceptanceResult(
            status="needs_human",
            checks=[],
            summary="no machine-checkable file deliverables specified; open-ended output requires human review",
        )

    ws = Path(workspace)
    results: list[dict[str, Any]] = []
    any_failed = False
    any_error = False
    any_human = False

    for chk in checks:
        if chk.kind == "human_review":
            any_human = True
            results.append({
                "check_id": chk.check_id,
                "kind": chk.kind,
                "status": "needs_human",
                "detail": chk.description or "requires human confirmation",
            })
            continue

        if not chk.path:
            any_error = True
            results.append({
                "check_id": chk.check_id,
                "kind": chk.kind,
                "status": "error",
                "detail": "check missing target path",
            })
            continue

        target = (ws / chk.path).resolve()
        try:
            target.relative_to(ws.resolve())
        except ValueError:
            any_error = True
            results.append({
                "check_id": chk.check_id,
                "kind": chk.kind,
                "path": chk.path,
                "status": "error",
                "detail": "target path escapes workspace",
            })
            continue

        if not target.is_file():
            any_failed = True
            results.append({
                "check_id": chk.check_id,
                "kind": chk.kind,
                "path": chk.path,
                "status": "failed",
                "detail": "file missing",
            })
            continue

        size = target.stat().st_size
        if size < max(1, int(chk.min_bytes)):
            any_failed = True
            results.append({
                "check_id": chk.check_id,
                "kind": chk.kind,
                "path": chk.path,
                "status": "failed",
                "detail": f"file empty or below min_bytes ({size} < {chk.min_bytes})",
            })
            continue

        if chk.kind == "file_nonempty":
            results.append({
                "check_id": chk.check_id,
                "kind": chk.kind,
                "path": chk.path,
                "status": "passed",
                "detail": f"file exists ({size} bytes)",
            })
            continue

        if chk.kind == "junit_passed":
            ok, detail = _check_junit(target, chk.required_keys)
            any_failed |= not ok
            results.append({
                "check_id": chk.check_id, "kind": chk.kind, "path": chk.path,
                "status": "passed" if ok else "failed", "detail": detail,
            })
            continue

        if chk.kind in ("json_valid", "json_schema"):
            try:
                parsed = json.loads(target.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError) as exc:
                any_failed = True
                results.append({
                    "check_id": chk.check_id,
                    "kind": chk.kind,
                    "path": chk.path,
                    "status": "failed",
                    "detail": f"invalid JSON: {exc}",
                })
                continue

            if chk.kind == "json_schema":
                if chk.min_items and not chk.nonempty_list_keys:
                    count = len(parsed) if isinstance(parsed, list) else None
                    ok = count is not None and count >= chk.min_items and not chk.required_keys
                    any_failed |= not ok
                    results.append({
                        "check_id": chk.check_id, "kind": chk.kind, "path": chk.path,
                        "status": "passed" if ok else "failed",
                        "detail": f"expected top-level array with >= {chk.min_items} items, got {count}",
                    })
                    continue
                if not isinstance(parsed, dict):
                    any_failed = True
                    results.append({
                        "check_id": chk.check_id,
                        "kind": chk.kind,
                        "path": chk.path,
                        "status": "failed",
                        "detail": "expected top-level JSON object",
                    })
                    continue
                missing = [k for k in chk.required_keys if k not in parsed]
                empty_lists = [
                    k for k in chk.nonempty_list_keys
                    if not isinstance(parsed.get(k), list) or len(parsed[k]) < max(1, chk.min_items)
                ]
                if missing or empty_lists:
                    any_failed = True
                    parts = []
                    if missing:
                        parts.append(f"missing keys: {missing}")
                    if empty_lists:
                        parts.append(f"expected >= {max(1, chk.min_items)} items in arrays: {empty_lists}")
                    results.append({
                        "check_id": chk.check_id,
                        "kind": chk.kind,
                        "path": chk.path,
                        "status": "failed",
                        "detail": "; ".join(parts),
                    })
                    continue

            results.append({
                "check_id": chk.check_id,
                "kind": chk.kind,
                "path": chk.path,
                "status": "passed",
                "detail": "valid JSON matching declared schema",
            })
            continue

        any_error = True
        results.append({
            "check_id": chk.check_id,
            "kind": chk.kind,
            "status": "error",
            "detail": f"unknown check kind: {chk.kind}",
        })

    if any_error:
        status = "error"
    elif any_failed:
        status = "failed"
    elif any_human:
        status = "needs_human"
    else:
        status = "passed"

    passed_n = sum(1 for r in results if r["status"] == "passed")
    return AcceptanceResult(
        status=status,
        checks=results,
        summary=f"{passed_n}/{len(results)} checks passed (status={status})",
    )
