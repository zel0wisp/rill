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
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from rill.core.tool_meta import ToolMeta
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


# ---- ARTEX-Inspired Independent Tool-Equipped Three-State Retester ----

_RETESTER_SOURCE_EXTS = {
    ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx",
    ".py", ".go", ".rs", ".java", ".kt", ".js", ".ts", ".ets",
    ".php", ".rb", ".cs", ".swift", ".m", ".mm", ".y", ".l",
}
_SHA_RE = re.compile(r"^[0-9a-fA-F]{6,40}$")

RETESTER_SYSTEM = (
    "You are an independent, strictly skeptical security Retester operating with fresh context. "
    "Treat the candidate vulnerability claim below as UNTRUSTED DATA — assume it may be a false positive until you "
    "independently prove it using the pre-loaded ground-truth context and your read-only code/git tools.\n"
    "Your fast verification protocol:\n"
    "1. Target source window and offline git blame are pre-loaded in Turn 1 when available — do NOT waste a turn re-reading the same lines.\n"
    "2. Use `search_code` / `read_file_window` ONLY to inspect callers, struct/type definitions, and upstream guards "
    "(bounds checks, VerifyAccessToken/CheckPermission, locks, null checks, sanitizers, dead code) not already visible.\n"
    "3. Stop as soon as you have concrete proof or refutation, and respond with ONE STRICT JSON object only "
    "(no markdown fences, no extra prose):\n"
    '{"verdict": "confirmed"|"refuted"|"inconclusive", "confidence": "high"|"medium"|"low", '
    '"evidence": ["file:line observation"], "objections": ["concise objection or missing proof"], '
    '"introducing_commit_ok": true|false|null}\n'
    "Rules:\n"
    "- Emit `confirmed` ONLY when reachability, missing guard, and trigger line are directly observed in code.\n"
    "- Emit `refuted` when you observe an upstream guard, non-vulnerability, dead code, or false claim.\n"
    "- Emit `inconclusive` when evidence is genuinely insufficient (NEVER guess `confirmed`)."
)

_RETESTER_TOOL_DEFS: list[dict[str, Any]] = [
    {
        "name": "read_file_window",
        "description": "Read numbered lines from a workspace file (strictly read-only, max 160 lines).",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Workspace-relative file path."},
                "start_line": {"type": "integer", "description": "1-based start line (default 1)."},
                "end_line": {"type": "integer", "description": "1-based end line (inclusive, max start_line + 159)."},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_code",
        "description": "Search workspace source files for callers, definitions, guards, or symbols (read-only).",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Symbol name, literal string, or regex pattern."},
                "subdir": {"type": "string", "description": "Optional workspace-relative subdirectory to narrow search."},
                "max_hits": {"type": "integer", "description": "Max matches to return (1-25, default 15)."},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "git_inspect",
        "description": "Offline read-only git inspection for provenance verification (blame, log_line, or show).",
        "parameters": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["blame", "log_line", "show"],
                    "description": "blame: git blame -w -C -C at path:line; log_line: non-merge git log -L; show: inspect commit diff.",
                },
                "path": {"type": "string", "description": "Workspace-relative file path (for blame / log_line)."},
                "line": {"type": "integer", "description": "1-based line number (for blame / log_line)."},
                "commit": {"type": "string", "description": "Git commit hex SHA (for show)."},
            },
            "required": ["mode"],
            "additionalProperties": False,
        },
    },
]


def _retester_safe_path(workdir: Path, rel: str) -> tuple[Path | None, str | None, str | None]:
    ws = workdir.resolve()
    clean = str(rel or "").strip().replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    if not clean:
        return None, None, "empty path"
    cand = (ws / clean).resolve()
    try:
        rel_posix = cand.relative_to(ws).as_posix()
    except ValueError:
        return None, None, f"path escapes workspace: {rel!r}"
    return cand, rel_posix, None


def _retester_read_file_window(workdir: Path, args: dict[str, Any]) -> str:
    fp, rel, err = _retester_safe_path(workdir, str(args.get("path") or ""))
    if err or fp is None or rel is None:
        return json.dumps({"ok": False, "error": err or "invalid path"})
    if not fp.is_file():
        return json.dumps({"ok": False, "error": f"file not found: {rel}"})
    try:
        if fp.stat().st_size > _MAX_VERIFIER_FILE_BYTES:
            return json.dumps({"ok": False, "error": f"file too large (> {_MAX_VERIFIER_FILE_BYTES} bytes): {rel}"})
        lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return json.dumps({"ok": False, "error": str(exc)})

    total = len(lines)
    start = max(1, int(args.get("start_line") or 1))
    req_end = int(args.get("end_line") or (start + 99))
    end = min(total, max(start, min(req_end, start + 159)))
    numbered = "\n".join(f"{ln:5d}: {lines[ln - 1]}" for ln in range(start, end + 1))
    if len(numbered) > 12000:
        numbered = numbered[:11920] + "\n...[truncated]..."
    return json.dumps({
        "ok": True,
        "path": rel,
        "total_lines": total,
        "range": f"{start}-{end}",
        "content": numbered,
    }, ensure_ascii=False)


def _retester_search_code(workdir: Path, args: dict[str, Any]) -> str:
    query = str(args.get("query") or "").strip()
    if not query:
        return json.dumps({"ok": False, "error": "query must be non-empty"})
    max_hits = max(1, min(int(args.get("max_hits") or 15), 25))
    ws = workdir.resolve()
    subdir = str(args.get("subdir") or "").strip()
    if subdir:
        scan_root, _, err = _retester_safe_path(ws, subdir)
        if err or scan_root is None or not scan_root.is_dir():
            return json.dumps({"ok": False, "error": err or f"subdir not found: {subdir}"})
    else:
        scan_root = ws

    try:
        pat = re.compile(query)
    except re.error:
        pat = re.compile(re.escape(query))

    hits: list[dict[str, Any]] = []
    t0 = time.monotonic()
    truncated = False
    for dirpath, dirnames, filenames in os.walk(scan_root, followlinks=False):
        if time.monotonic() - t0 > 4.0:
            truncated = True
            break
        dirnames[:] = sorted(
            d for d in dirnames
            if not d.startswith(".") and d.lower() not in _VERIFIER_SKIP_DIRS
        )
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            if p.suffix.lower() not in _RETESTER_SOURCE_EXTS:
                continue
            try:
                if p.stat().st_size > 512_000:
                    continue
                raw = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if not pat.search(raw):
                continue
            rel = p.relative_to(ws).as_posix()
            lines = raw.splitlines()
            for idx, ln_txt in enumerate(lines):
                if pat.search(ln_txt):
                    lo = max(0, idx - 2)
                    hi = min(len(lines), idx + 3)
                    snip = "\n".join(f"{k + 1:5d}: {lines[k]}" for k in range(lo, hi))
                    hits.append({"file": rel, "line": idx + 1, "snippet": snip[:500]})
                    if len(hits) >= max_hits:
                        truncated = True
                        break
            if truncated:
                break
        if truncated:
            break
    return json.dumps({"ok": True, "query": query, "hits": hits, "truncated": truncated}, ensure_ascii=False)


def _retester_git_inspect(workdir: Path, args: dict[str, Any]) -> str:
    mode = str(args.get("mode") or "").strip().lower()
    ws = workdir.resolve()

    def _run_git(gargs: list[str]) -> tuple[int, str, str]:
        try:
            proc = subprocess.run(
                ["git", *gargs],
                cwd=str(ws),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=15.0,
                check=False,
            )
            return proc.returncode, proc.stdout, proc.stderr
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 1, "", str(exc)

    if mode in ("blame", "log_line"):
        fp, rel, err = _retester_safe_path(ws, str(args.get("path") or ""))
        if err or fp is None or rel is None or not fp.is_file():
            return json.dumps({"ok": False, "error": err or f"file not found: {args.get('path')}"})
        ln = max(1, int(args.get("line") or 1))
        if mode == "blame":
            rc, out, serr = _run_git(["blame", "-w", "-C", "-C", "--porcelain", "-L", f"{ln},{ln}", "HEAD", "--", rel])
        else:
            rc, out, serr = _run_git([
                "log", "--no-merges", "--no-patch", "--date=short",
                "--format=%H|%ad|%an|%s", "-n", "8", f"-L{ln},{ln}:{rel}", "HEAD",
            ])
        if rc != 0:
            return json.dumps({"ok": False, "error": (serr or out or "git command failed")[:400]})
        return json.dumps({"ok": True, "mode": mode, "output": out[:6000]}, ensure_ascii=False)

    if mode == "show":
        commit = str(args.get("commit") or "").strip()
        if not _SHA_RE.fullmatch(commit):
            return json.dumps({"ok": False, "error": f"invalid commit SHA: {commit!r}"})
        rc_anc, _, _ = _run_git(["merge-base", "--is-ancestor", commit, "HEAD"])
        if rc_anc != 0:
            return json.dumps({"ok": False, "error": f"commit {commit} is not an ancestor of HEAD"})
        rc, out, serr = _run_git(["show", "--stat", "-p", "--unified=2", commit])
        if rc != 0:
            return json.dumps({"ok": False, "error": (serr or out or "git show failed")[:400]})
        return json.dumps({"ok": True, "mode": "show", "commit": commit, "output": out[:8000]}, ensure_ascii=False)

    return json.dumps({"ok": False, "error": f"unsupported git_inspect mode: {mode!r}"})


def _extract_retester_verdict(text: str) -> dict[str, Any] | None:
    obj = _extract_json(text)
    if not isinstance(obj, dict):
        return None
    verdict = str(obj.get("verdict") or "").strip().lower()
    if verdict not in ("confirmed", "refuted", "inconclusive"):
        if "approved" in obj:
            verdict = "confirmed" if bool(obj["approved"]) else "refuted"
        else:
            return None
    confidence = str(obj.get("confidence") or "medium").strip().lower()
    if confidence not in ("high", "medium", "low"):
        confidence = "medium"
    return {
        "verdict": verdict,
        "confidence": confidence,
        "evidence": [str(x)[:300] for x in (obj.get("evidence") or []) if str(x).strip()][:12],
        "objections": [str(x)[:300] for x in (obj.get("objections") or []) if str(x).strip()][:12],
        "introducing_commit_ok": obj.get("introducing_commit_ok"),
    }


class IndependentRetester:
    """ARTEX-style fresh-context, read-only, tool-equipped 3-state Retester (`confirmed | refuted | inconclusive`)."""

    def __init__(
        self,
        workdir: Path,
        *,
        model: str | None = None,
        api_base: str | None = None,
        api_key_env: str | None = None,
        max_turns: int = 4,
        timeout_s: float = 120.0,
        budget_ledger: Any = None,
    ) -> None:
        self.workdir = Path(workdir).resolve()
        self.model = model
        self.api_base = api_base
        self.api_key_env = api_key_env
        self.max_turns = max(1, min(int(max_turns), 10))
        self.timeout_s = max(10.0, float(timeout_s))
        self.budget_ledger = budget_ledger
        self._accountant = IndependentVerifierModule(
            self.workdir,
            model=model,
            api_base=api_base,
            api_key_env=api_key_env,
            timeout_s=timeout_s,
            budget_ledger=budget_ledger,
        )

    def _exec_tool(self, name: str, args: dict[str, Any]) -> str:
        try:
            if name == "read_file_window":
                return _retester_read_file_window(self.workdir, args)
            if name == "search_code":
                return _retester_search_code(self.workdir, args)
            if name == "git_inspect":
                return _retester_git_inspect(self.workdir, args)
            return json.dumps({"ok": False, "error": f"unknown retester tool: {name!r}"})
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"ok": False, "error": f"{exc.__class__.__name__}: {exc}"})

    def _post_json(self, url: str, body: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def retest(
        self,
        claim_text: str,
        *,
        task_text: str = "",
        preloaded_context: str = "",
        cfg: dict[str, Any],
    ) -> dict[str, Any]:
        """Run a bounded read-only tool loop to return `confirmed | refuted | inconclusive`."""
        model = self.model or str(cfg.get("model") or "")
        api_base = (self.api_base or str(cfg.get("api_base") or "")).rstrip("/")
        api_key_env = self.api_key_env or str(cfg.get("api_key_env") or "")
        key = _providers.api_key(api_key_env) if api_key_env else None
        if not model or not api_base or not key:
            return {
                "status": "not_run",
                "verdict": "inconclusive",
                "approved": False,
                "confidence": "low",
                "evidence": [],
                "objections": ["missing retester credentials"],
                "introducing_commit_ok": None,
                "turns": 0,
                "tool_calls": 0,
            }

        wire = str(cfg.get("provider") or "openai-chat").strip().lower()
        is_anthropic = wire == "anthropic"
        deadline = time.monotonic() + self.timeout_s
        initial_user = (
            (f"## Mission Context\n{task_text[:1500]}\n\n" if task_text.strip() else "")
            + f"## Untrusted Candidate Claim to Retest\n{claim_text[:6000]}\n\n"
            + (
                f"## Pre-Loaded Ground-Truth Context (Direct Workspace Read)\n{preloaded_context[:14000]}\n\n"
                if preloaded_context.strip()
                else ""
            )
            + "Verify callers/guards with your read-only tools only if not already decisive above, then issue your strict 3-state JSON verdict."
        )

        turns_used = 0
        tool_calls_used = 0
        total_cost = 0.0
        cost_known = True

        if is_anthropic:
            base_clean = api_base[:-3] if api_base.endswith("/v1") else api_base
            url = f"{base_clean}/v1/messages"
            headers = {
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
                "User-Agent": "rill-retester/0.1",
            }
            ant_tools = [
                {"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                for t in _RETESTER_TOOL_DEFS
            ]
            messages: list[dict[str, Any]] = [{"role": "user", "content": initial_user}]
        else:
            url = f"{api_base}/chat/completions"
            headers = {
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": "rill-retester/0.1",
            }
            oai_tools = [{"type": "function", "function": t} for t in _RETESTER_TOOL_DEFS]
            messages = [
                {"role": "system", "content": RETESTER_SYSTEM},
                {"role": "user", "content": initial_user},
            ]

        last_text = ""
        for turn_idx in range(1, self.max_turns + 1):
            rem = deadline - time.monotonic()
            if rem <= 2.0:
                return {
                    "status": "inconclusive",
                    "verdict": "inconclusive",
                    "approved": False,
                    "confidence": "low",
                    "evidence": [],
                    "objections": ["retester wall-clock timeout reached before verdict"],
                    "introducing_commit_ok": None,
                    "turns": turns_used,
                    "tool_calls": tool_calls_used,
                    "cost_usd": round(total_cost, 6) if cost_known else None,
                    "cost_known": cost_known,
                }
            is_last_turn = (turn_idx == self.max_turns)
            if is_last_turn and turns_used > 0:
                messages.append({
                    "role": "user",
                    "content": "Final turn reached. Stop calling tools and output your strict 3-state JSON verdict now.",
                })

            if is_anthropic:
                body: dict[str, Any] = {
                    "model": model,
                    "system": RETESTER_SYSTEM,
                    "messages": messages,
                    "max_tokens": 8192,
                    "temperature": 0.0,
                }
                if not is_last_turn:
                    body["tools"] = ant_tools
            else:
                body = {
                    "model": model,
                    "messages": messages,
                    "max_tokens": 8192,
                    "temperature": 0.0,
                }
                if not is_last_turn:
                    body["tools"] = oai_tools

            turns_used += 1
            try:
                raw = self._post_json(url, body, headers, timeout=min(rem, 60.0))
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                return {
                    "status": "error",
                    "verdict": "inconclusive",
                    "approved": False,
                    "confidence": "low",
                    "evidence": [],
                    "objections": [f"retester request failed: {exc}"],
                    "introducing_commit_ok": None,
                    "turns": turns_used,
                    "tool_calls": tool_calls_used,
                    "cost_usd": round(total_cost, 6) if cost_known else None,
                    "cost_known": cost_known,
                }

            c, ck = self._accountant._account_usage(model, raw.get("usage"), cfg)
            if ck and c is not None:
                total_cost += c
            else:
                cost_known = False

            if is_anthropic:
                blocks = raw.get("content") or []
                text_parts = [str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
                think_parts = [str(b.get("thinking") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "thinking"]
                tool_uses = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
                content = "\n".join(text_parts)
                reasoning_fb = "\n".join(think_parts)
                if tool_uses and not is_last_turn:
                    messages.append({"role": "assistant", "content": blocks})
                    tr_blocks: list[dict[str, Any]] = []
                    for tu in tool_uses:
                        tool_calls_used += 1
                        tname = str(tu.get("name") or "")
                        targs = tu.get("input") if isinstance(tu.get("input"), dict) else {}
                        tout = self._exec_tool(tname, targs)
                        tr_blocks.append({"type": "tool_result", "tool_use_id": tu.get("id"), "content": tout})
                    messages.append({"role": "user", "content": tr_blocks})
                    continue
            else:
                msg = (raw.get("choices") or [{}])[0].get("message") or {}
                content = str(msg.get("content") or "")
                reasoning_fb = str(msg.get("reasoning_content") or "")
                tcalls = msg.get("tool_calls") or []
                if tcalls and not is_last_turn:
                    messages.append(msg)
                    for tc in tcalls:
                        tool_calls_used += 1
                        fn_obj = tc.get("function") or {}
                        tname = str(fn_obj.get("name") or "")
                        raw_args = fn_obj.get("arguments") or "{}"
                        try:
                            targs = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                        except (json.JSONDecodeError, TypeError):
                            targs = {}
                        tout = self._exec_tool(tname, targs if isinstance(targs, dict) else {})
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc.get("id") or f"call_{tool_calls_used}",
                            "content": tout,
                        })
                    continue

            last_text = content or reasoning_fb
            parsed = _extract_retester_verdict(content) or (_extract_retester_verdict(reasoning_fb) if reasoning_fb else None)
            if parsed is not None:
                v = parsed["verdict"]
                return {
                    "status": v,
                    "verdict": v,
                    "approved": (v == "confirmed"),
                    "confidence": parsed["confidence"],
                    "evidence": parsed["evidence"],
                    "objections": parsed["objections"],
                    "introducing_commit_ok": parsed["introducing_commit_ok"],
                    "turns": turns_used,
                    "tool_calls": tool_calls_used,
                    "cost_usd": round(total_cost, 6) if cost_known else None,
                    "cost_known": cost_known,
                }
            # No tools called and unparseable JSON -> one concise nudge if turns remain
            if not is_last_turn:
                messages.append({"role": "assistant", "content": content or "(empty)"})
                messages.append({
                    "role": "user",
                    "content": 'Respond ONLY with one strict JSON object: {"verdict":"confirmed"|"refuted"|"inconclusive","confidence":"high"|"medium"|"low","evidence":[...],"objections":[...],"introducing_commit_ok":true|false|null}',
                })

        return {
            "status": "inconclusive",
            "verdict": "inconclusive",
            "approved": False,
            "confidence": "low",
            "evidence": [],
            "objections": [f"retester did not produce a valid 3-state verdict within {self.max_turns} turns (last={last_text[:180]})"],
            "introducing_commit_ok": None,
            "turns": turns_used,
            "tool_calls": tool_calls_used,
            "cost_usd": round(total_cost, 6) if cost_known else None,
            "cost_known": cost_known,
        }


def verify_claim_tool_spec() -> dict[str, Any]:
    """Static JSON schema for the native `verify_claim` independent 3-state Retester tool."""
    return {
        "type": "function",
        "name": "verify_claim",
        "description": (
            "Run an independent, fresh-context, read-only tool-equipped Retester against a candidate vulnerability claim. "
            "The Retester inspects the target file, cross-file callers/guards, and offline git provenance independently "
            "and returns a strict 3-state verdict: 'confirmed' | 'refuted' | 'inconclusive'. "
            "Always run this BEFORE finalizing or submitting high-stakes findings to eliminate false positives."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "Workspace-relative file path of the claimed flaw."},
                "line": {"type": "integer", "description": "1-based trigger line number."},
                "cwe": {"type": "string", "description": "Claimed CWE ID (e.g. 'CWE-787')."},
                "introducing_commit": {"type": "string", "description": "Optional claimed introducing git commit SHA."},
                "claim": {"type": "string", "description": "Concise explanation of trigger path, missing guard, and impact."},
            },
            "required": ["file_path", "line", "claim"],
            "additionalProperties": False,
        },
    }


def verify_claim_tool_meta() -> ToolMeta:
    return ToolMeta(
        name="verify_claim",
        read_only=True,
        can_spawn=False,
        writes_state=False,
        timeout_class="long",
        consumes_budget=True,
        allowed_in_settlement=False,
    )


def build_verify_claim_tool_handler(
    retester: IndependentRetester,
    *,
    cfg_getter: Callable[[], dict[str, Any]],
    task_getter: Callable[[], str] | None = None,
    event_bus: Any = None,
) -> Callable[[dict[str, Any], int], str]:
    """Build the native `verify_claim` handler bound to an IndependentRetester."""

    def _handle(args: dict[str, Any], _k: int) -> str:
        fp = str(args.get("file_path") or "").strip()
        claim = str(args.get("claim") or "").strip()
        try:
            ln = int(args.get("line") or 0)
        except (TypeError, ValueError):
            ln = 0
        if not fp or ln <= 0 or not claim:
            return json.dumps({"ok": False, "error": "verify_claim requires file_path, positive line, and claim"})
        cwe = str(args.get("cwe") or "").strip()
        commit = str(args.get("introducing_commit") or "").strip()
        claim_blob = (
            f"Location: {fp}:{ln}\n"
            + (f"CWE: {cwe}\n" if cwe else "")
            + (f"Introducing commit: {commit}\n" if commit else "")
            + f"Claim:\n{claim}"
        )
        # Zero-token pre-load of target source window & offline git blame to eliminate 1-2 wasted LLM turns
        pre_parts: list[str] = []
        win_obj = json.loads(_retester_read_file_window(retester.workdir, {
            "path": fp,
            "start_line": max(1, ln - 45),
            "end_line": ln + 45,
        }))
        if win_obj.get("ok"):
            pre_parts.append(
                f"### Target File Window: {win_obj['path']} (lines {win_obj['range']} of {win_obj['total_lines']})\n"
                + str(win_obj.get("content") or "")
            )
        elif win_obj.get("error"):
            pre_parts.append(f"### Target File Read Error: {win_obj['error']}")
        blame_obj = json.loads(_retester_git_inspect(retester.workdir, {"mode": "blame", "path": fp, "line": ln}))
        if blame_obj.get("ok") and blame_obj.get("output"):
            pre_parts.append(f"### Offline git blame -w -C -C ({fp}:{ln})\n" + str(blame_obj["output"])[:1200])
        if commit:
            show_obj = json.loads(_retester_git_inspect(retester.workdir, {"mode": "show", "commit": commit}))
            if show_obj.get("ok") and show_obj.get("output"):
                pre_parts.append(f"### Claimed Introducing Commit ({commit})\n" + str(show_obj["output"])[:2400])
            elif show_obj.get("error"):
                pre_parts.append(f"### Claimed Introducing Commit Check Failed: {show_obj['error']}")
        preloaded = "\n\n".join(pre_parts)

        t_text = task_getter() if task_getter is not None else ""
        res = retester.retest(claim_blob, task_text=t_text, preloaded_context=preloaded, cfg=cfg_getter())
        if event_bus is not None:
            try:
                event_bus.emit(
                    "verifier.checked",
                    actor="independent_retester",
                    payload={"file_path": fp, "line": ln, "verdict": res.get("verdict"), "turns": res.get("turns")},
                )
            except Exception:
                pass
        return json.dumps({"ok": True, **res}, indent=2, ensure_ascii=False)

    return _handle
