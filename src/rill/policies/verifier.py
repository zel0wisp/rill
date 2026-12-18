"""Independent, zero-prior-bias Evidence-First Verifier.

Prevents false positives in code auditing and protects against wrong-answer cooldowns
or Trap Bans on competitive platforms (like OpenHarmony CTF).

When the main agent proposes a final answer (`before_finish_hook`), this module runs a
fresh, stateless single-turn LLM call that sees ONLY:
  1. The original task objective.
  2. The main agent's final claim/report (NOT its internal chain of thought).
  3. Ground-truth raw source excerpts read directly from the workspace files cited.

If the independent verifier finds a clear contradiction (e.g., an overlooked bounds
check, allowlist sanitizer, or unverified flag guess), it returns a concise objection
note so the main agent re-verifies before finalizing.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from rill.runtime import providers as _providers

_VERIFIER_SKIP_DIRS = {
    ".git", ".rill", ".freehand", ".venv", "venv", "node_modules", "__pycache__",
    "build", "dist", "out", "target", ".pytest_cache",
}
_PATH_TOKEN_RE = re.compile(
    r"[A-Za-z0-9_./-]+\.(?:c|cc|cpp|cxx|h|hh|hpp|hxx|py|go|rs|java|kt|js|ts|ets|php|rb|cs|swift|m|mm|y|l)\b"
)
_PATH_LINE_RE = re.compile(
    r"(?P<path>[A-Za-z0-9_./-]+\.(?:c|cc|cpp|cxx|h|hh|hpp|hxx|py|go|rs|java|kt|js|ts|ets|php|rb|cs|swift|m|mm|y|l))"
    r"(?::(?P<start>[1-9][0-9]*)(?:-(?P<end>[1-9][0-9]*))?|\s*(?:\(|,)?\s*(?:lines?|L)\s*(?P<lstart>[1-9][0-9]*)(?:\s*[-–]\s*(?P<lend>[1-9][0-9]*))?)",
    re.IGNORECASE,
)
_MAX_VERIFIER_FILE_BYTES = 2_000_000
_LINE_WINDOW_RADIUS = 60

VERIFIER_SYSTEM = (
    "You are an independent, skeptical security verifier. You did NOT produce the report below. "
    "Verify every claimed vulnerability or CTF flag strictly against the provided ground-truth source files "
    "and concrete execution evidence. Check for overlooked bounds checks, overflow-safe checks, input allowlists, "
    "dead code, or unverified guesses. "
    'Keep reasoning brief and respond with ONE STRICT JSON object only (no markdown fences, no extra prose): '
    '{"approved": true|false, "objections": ["concise objection 1", ...]}. '
    "Approve if all reported claims are genuinely valid and evidenced (do not nitpick formatting)."
)


def _extract_cited_line_ranges(reply: str) -> dict[str, list[tuple[int, int]]]:
    """Map normalized relative path / basename to cited `(start, end)` 1-based line ranges."""
    by_key: dict[str, list[tuple[int, int]]] = {}
    for m in _PATH_LINE_RE.finditer(reply):
        norm = m.group("path").lstrip("./").replace("\\", "/")
        s_raw = m.group("start") or m.group("lstart")
        e_raw = m.group("end") or m.group("lend") or s_raw
        if not s_raw:
            continue
        start = int(s_raw)
        end = max(start, int(e_raw))
        by_key.setdefault(norm, []).append((start, end))
        base = Path(norm).name
        if base != norm:
            by_key.setdefault(base, []).append((start, end))
    return by_key


def _format_file_for_verifier(rel: str, text: str, ranges: list[tuple[int, int]], *, max_chars: int) -> str:
    """Render either merged line-centered windows around cited lines or the file head within `max_chars`."""
    lines = text.splitlines()
    total = len(lines)
    if total == 0:
        return f"=== FILE: {rel} (empty) ===\n"

    if ranges:
        windows: list[tuple[int, int]] = []
        for s, e in sorted(ranges):
            lo = max(1, min(s, total) - _LINE_WINDOW_RADIUS)
            hi = min(total, max(e, 1) + _LINE_WINDOW_RADIUS)
            if windows and lo <= windows[-1][1] + 5:
                windows[-1] = (windows[-1][0], max(windows[-1][1], hi))
            else:
                windows.append((lo, hi))
        parts = [f"=== FILE: {rel} (total {total} lines; showing cited windows) ==="]
        used = len(parts[0]) + 1
        for lo, hi in windows:
            hdr = f"--- lines {lo}-{hi} ---"
            seg_lines = [hdr] + [f"{ln:5d}: {lines[ln - 1]}" for ln in range(lo, hi + 1)]
            seg = "\n".join(seg_lines) + "\n"
            if used + len(seg) > max_chars:
                rem = max_chars - used
                if rem > 200:
                    parts.append(seg[:rem] + "\n...[window truncated]...")
                break
            parts.append(seg)
            used += len(seg)
        return "\n".join(parts) + "\n"

    numbered = "\n".join(f"{i+1:5d}: {line}" for i, line in enumerate(lines))
    block = f"=== FILE: {rel} (total {total} lines) ===\n{numbered}\n"
    if len(block) > max_chars:
        return block[:max_chars] + "\n...[truncated]...\n"
    return block


def _collect_ground_truth_snippets(workdir: Path, reply: str, max_chars: int = 24000, max_walk_s: float = 3.0) -> str:
    """Read cited workspace source files directly from disk without descending into .git/build trees."""
    workdir = Path(workdir).resolve()
    if not workdir.is_dir():
        return ""

    cited_tokens = list(dict.fromkeys(_PATH_TOKEN_RE.findall(reply)))
    if not cited_tokens:
        return ""
    cited_lines = _extract_cited_line_ranges(reply)

    candidates: list[Path] = []
    seen: set[Path] = set()
    wanted_names: set[str] = set()
    wanted_rels: set[str] = set()

    # Fast O(1) direct path resolution first
    for tok in cited_tokens:
        norm = tok.lstrip("./").replace("\\", "/")
        wanted_rels.add(norm)
        wanted_names.add(Path(norm).name)
        direct = workdir / norm
        if direct.is_file() and direct not in seen:
            try:
                if direct.stat().st_size <= _MAX_VERIFIER_FILE_BYTES:
                    seen.add(direct)
                    candidates.append(direct)
            except OSError:
                pass

    # Pruned os.walk fallback for basenames / sub-repo relative paths (never enters .git / node_modules / build)
    if len(candidates) < 12 and wanted_names:
        t0 = time.monotonic()
        for dirpath, dirnames, filenames in os.walk(workdir, followlinks=False):
            if time.monotonic() - t0 > max_walk_s or len(candidates) >= 12:
                break
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and d.lower() not in _VERIFIER_SKIP_DIRS
            )
            for fn in sorted(filenames):
                if fn not in wanted_names:
                    continue
                p = Path(dirpath) / fn
                if p in seen:
                    continue
                rel = p.relative_to(workdir).as_posix()
                if any(rel == wr or rel.endswith("/" + wr) for wr in wanted_rels) or fn in wanted_names:
                    try:
                        if p.stat().st_size <= _MAX_VERIFIER_FILE_BYTES:
                            seen.add(p)
                            candidates.append(p)
                            if len(candidates) >= 12:
                                break
                    except OSError:
                        pass

    selected = candidates[:12]
    if not selected:
        return ""

    chunks: list[str] = []
    used = 0
    for idx, p in enumerate(selected):
        rel = p.relative_to(workdir).as_posix()
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        remaining_files = max(1, len(selected) - idx)
        remaining_budget = max_chars - used
        if remaining_budget < 400:
            break
        per_file_cap = max(2500, remaining_budget // remaining_files)
        per_file_cap = min(per_file_cap, remaining_budget)
        ranges = cited_lines.get(rel) or cited_lines.get(p.name) or []
        block = _format_file_for_verifier(rel, text, ranges, max_chars=per_file_cap)
        chunks.append(block)
        used += len(block)
    return "\n".join(chunks)


def _extract_json(text: str) -> dict[str, Any] | None:
    """Extract a JSON verdict object without choking on code fences or braces in prose."""
    text = text.strip()
    if not text:
        return None
    # 1. Fast path: entire response is already valid JSON
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # 2. Check fenced ```json ... ``` or ``` ... ``` blocks (prefer the last block containing "approved")
    fenced_dicts: list[dict[str, Any]] = []
    for fm in re.finditer(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE):
        try:
            obj = json.loads(fm.group(1).strip())
            if isinstance(obj, dict):
                fenced_dicts.append(obj)
        except json.JSONDecodeError:
            continue
    for obj in reversed(fenced_dicts):
        if "approved" in obj:
            return obj
    if fenced_dicts:
        return fenced_dicts[-1]

    # 3. Balanced JSONDecoder scan across all `{` positions (handles stray `{code}` in preamble)
    decoder = json.JSONDecoder()
    found_dicts: list[dict[str, Any]] = []
    pos = 0
    while True:
        idx = text.find("{", pos)
        if idx == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, idx)
            if isinstance(obj, dict):
                found_dicts.append(obj)
            pos = max(end, idx + 1)
        except json.JSONDecodeError:
            pos = idx + 1
    for obj in reversed(found_dicts):
        if "approved" in obj:
            return obj
    return found_dicts[-1] if found_dicts else None


class IndependentVerifierModule:
    def __init__(
        self,
        workdir: Path,
        *,
        model: str | None = None,
        api_base: str | None = None,
        api_key_env: str | None = None,
        timeout_s: float = 120.0,
        budget_ledger: Any = None,
    ) -> None:
        self.workdir = Path(workdir)
        self.model = model
        self.api_base = api_base
        self.api_key_env = api_key_env
        self.timeout_s = timeout_s
        self.budget_ledger = budget_ledger
        self.checks_run = 0
        self.rejections = 0
        self.last_status: str = "not_run"  # "passed" | "failed" | "not_run" | "error"
        self.last_result: dict[str, Any] = {"status": "not_run", "approved": None, "objections": []}
        self.cost_usd: float = 0.0
        self.unknown_pricing_calls: int = 0
        self.total_input_tokens: int = 0
        self.total_output_tokens: int = 0

    def _account_usage(self, model: str, usage: dict[str, Any] | None, cfg: dict[str, Any]) -> tuple[float | None, bool]:
        if not isinstance(usage, dict):
            return None, False
        inp = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        out = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        cached = int(
            ((usage.get("prompt_tokens_details") or {}).get("cached_tokens"))
            or ((usage.get("input_tokens_details") or {}).get("cached_tokens"))
            or usage.get("cache_read_input_tokens")
            or 0
        )
        self.total_input_tokens += inp
        self.total_output_tokens += out

        from rill.runtime.agent import PRICING, base_model, cached_pricing

        if str(cfg.get("pricing_status") or "") == "partial":
            pr = None
        elif cfg.get("pricing_per_token") is not None:
            pr = cfg.get("pricing_per_token")
        else:
            pr = PRICING.get(base_model(model)) or cached_pricing(model)
        reported = usage.get("cost_usd")
        if pr:
            plain = max(inp - cached, 0)
            cost = round(
                plain * float(pr.get("input", 0))
                + cached * float(pr.get("cached_input", 0))
                + out * float(pr.get("output", 0)),
                6,
            )
            self.cost_usd = round(self.cost_usd + cost, 6)
            cost_known = True
        elif isinstance(reported, (int, float)):
            cost = round(float(reported), 6)
            self.cost_usd = round(self.cost_usd + cost, 6)
            cost_known = True
        else:
            cost = None
            cost_known = False
            self.unknown_pricing_calls += 1

        if self.budget_ledger is not None:
            self.budget_ledger.settle(
                "verifier",
                actual_usd=cost,
                cost_known=cost_known,
                actor="independent_verifier",
                model=model,
                input_tokens=inp,
                cached_tokens=cached,
                output_tokens=out,
            )
        return cost, cost_known

    def stats(self) -> dict[str, Any]:
        return {
            "checks_run": self.checks_run,
            "rejections": self.rejections,
            "last_status": self.last_status,
            "last_approved": self.last_result.get("approved"),
            "last_reason": self.last_result.get("reason") or self.last_result.get("error") or "",
            "cost_usd": round(self.cost_usd, 6),
            "cost_known": self.unknown_pricing_calls == 0,
            "unknown_pricing_calls": self.unknown_pricing_calls,
            "input_tokens": self.total_input_tokens,
            "output_tokens": self.total_output_tokens,
        }

    def verify(self, task_text: str, reply: str, *, cfg: dict[str, Any]) -> dict[str, Any]:
        model = self.model or str(cfg.get("model") or "")
        api_base = (self.api_base or str(cfg.get("api_base") or "")).rstrip("/")
        api_key_env = self.api_key_env or str(cfg.get("api_key_env") or "")
        key = _providers.api_key(api_key_env) if api_key_env else None
        if not model or not api_base or not key:
            res = {
                "status": "not_run",
                "approved": None,
                "objections": [],
                "reason": "missing verifier credentials",
            }
            self.last_status = "not_run"
            self.last_result = res
            return res

        snippets = _collect_ground_truth_snippets(self.workdir, reply)
        user_msg = (
            f"## Original Task\n{task_text[:2000]}\n\n"
            f"## Candidate Final Report\n{reply[:8000]}\n\n"
            f"## Ground-Truth Workspace Files\n{snippets or '(no source files referenced)'}"
        )
        wire = str(cfg.get("provider") or "openai-chat").strip().lower()
        is_anthropic = wire == "anthropic"
        if is_anthropic:
            base_clean = api_base[:-3] if api_base.endswith("/v1") else api_base
            url = f"{base_clean}/v1/messages"
            body = {
                "model": model,
                "system": VERIFIER_SYSTEM,
                "messages": [{"role": "user", "content": user_msg}],
                "max_tokens": 8192,
                "temperature": 0.0,
            }
            headers = {
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
                "User-Agent": "rill-verifier/0.3",
            }
        else:
            url = f"{api_base}/chat/completions"
            body = {
                "model": model,
                "messages": [
                    {"role": "system", "content": VERIFIER_SYSTEM},
                    {"role": "user", "content": user_msg},
                ],
                "max_tokens": 8192,
                "temperature": 0.0,
            }
            headers = {
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": "rill-verifier/0.3",
            }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
        )
        self.checks_run += 1
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = json.loads(resp.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            res = {
                "status": "error",
                "approved": None,
                "objections": [],
                "error": str(exc),
                "reason": f"verifier request failed: {exc}",
            }
            self.last_status = "error"
            self.last_result = res
            return res

        cost, cost_known = self._account_usage(model, raw.get("usage"), cfg)
        if is_anthropic:
            blocks = raw.get("content") or []
            content = "\n".join(
                str(b.get("text") or "")
                for b in blocks
                if isinstance(b, dict) and b.get("type") == "text"
            )
            reasoning_fallback = "\n".join(
                str(b.get("thinking") or "")
                for b in blocks
                if isinstance(b, dict) and b.get("type") == "thinking"
            )
        else:
            msg = (raw.get("choices") or [{}])[0].get("message") or {}
            content = str(msg.get("content") or "")
            reasoning_fallback = str(msg.get("reasoning_content") or "")

        parsed = _extract_json(content)
        if (not parsed or "approved" not in parsed) and reasoning_fallback:
            cand = _extract_json(reasoning_fallback)
            if cand and "approved" in cand:
                parsed = cand
        if not parsed or "approved" not in parsed:
            res = {
                "status": "error",
                "approved": None,
                "objections": [],
                "raw": content[:300],
                "reason": "verifier returned invalid or unparseable JSON",
                "usage": raw.get("usage"),
                "cost_usd": cost,
                "cost_known": cost_known,
            }
            self.last_status = "error"
            self.last_result = res
            return res

        approved = bool(parsed.get("approved"))
        objections = [str(x) for x in (parsed.get("objections") or []) if str(x).strip()]
        status = "passed" if approved else "failed"
        if not approved:
            self.rejections += 1
        res = {
            "status": status,
            "approved": approved,
            "objections": objections,
            "usage": raw.get("usage"),
            "cost_usd": cost,
            "cost_known": cost_known,
        }
        self.last_status = status
        self.last_result = res
        return res

    def before_finish(self, agent: Any, reply: str) -> str | None:
        task_path = agent.h / "task.md"
        task_text = task_path.read_text(encoding="utf-8", errors="replace") if task_path.exists() else ""
        res = self.verify(task_text, reply, cfg=agent.cfg)
        agent.journal(
            "verifier_check",
            status=res.get("status"),
            approved=res.get("approved"),
            objections=res.get("objections", []),
            reason=res.get("reason") or res.get("error") or "",
            cost_usd=res.get("cost_usd"),
            cost_known=res.get("cost_known"),
        )
        # Only reject when the verifier explicitly produced a "failed" verdict.
        # On "not_run" / "error", do NOT infinite-retry, but preserve the honest status in logs/summaries.
        if res.get("status") != "failed":
            return None
        objs = "; ".join(res.get("objections") or ["unspecified verification issue"])
        return (
            f"[harness] independent verifier rejected candidate final report: {objs}. "
            "Re-verify against the raw code/tool outputs, drop any false positives, and revise."
        )
