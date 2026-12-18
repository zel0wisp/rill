"""Emergent Sub-Agent Spawning, Shared Budget Pool, and Cross-Session Persistent Ledger.

Follows the Less-Than-Nothing + Cybernetics design:
- Does NOT hardcode rigid multi-agent roles/DAGs; gives the parent agent a lightweight
  sub-agent spawning primitive (`python -m rill.packs.security.subagent_cli`) so Coordinator/Scan/Verify
  organization emerges naturally only when the task scale warrants it.
- Enforces hard system-level governance guardrails:
    1. Max recursion depth (`max_depth=1` by default — prevents runaway spawning).
    2. Shared global cost & spawn-count budget across parent + all children (`budget.json`).
    3. GLM rate-limit serialization (concurrency=1) vs controlled parallelism (up to 3) on DeepSeek.
    4. Lossless parent-child `calltrace` tree under `<parent_session>/subagents/`.
    5. Persistent project-wide `ledger.json` preserving Hypotheses, Verified findings,
       Refuted items, and covered shards across sessions (no more discarded half-verified leads!).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any


class SharedBudgetPool:
    """File-backed budget & spawn-count controller shared across parent and child processes."""

    _lock = threading.Lock()

    def __init__(
        self,
        path: Path,
        *,
        max_subagents: int = 10,
        max_total_cost_usd: float | None = 0.50,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._default_max_subagents = int(max_subagents)
        self._default_max_cost_usd = max_total_cost_usd
        with self._lock:
            if not self.path.exists():
                self._write({
                    "max_subagents": self._default_max_subagents,
                    "max_total_cost_usd": self._default_max_cost_usd,
                    "spawned": 0,
                    "spent_usd": 0.0,
                    "history": [],
                })

    def _read(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {
                "max_subagents": self._default_max_subagents,
                "max_total_cost_usd": self._default_max_cost_usd,
                "spawned": 0,
                "spent_usd": 0.0,
                "history": [],
            }

    def _write(self, data: dict[str, Any]) -> None:
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def reserve(self, slug: str) -> tuple[bool, str, int]:
        with self._lock:
            d = self._read()
            if int(d.get("spawned", 0)) >= int(d.get("max_subagents", 10)):
                return False, f"subagent limit reached ({d['spawned']}/{d['max_subagents']})", 0
            cap = d.get("max_total_cost_usd")
            if cap is not None and float(d.get("spent_usd", 0.0)) >= float(cap):
                return False, f"global cost budget reached (${d['spent_usd']:.4f}/${float(cap):.4f})", 0
            d["spawned"] = int(d.get("spawned", 0)) + 1
            seq = d["spawned"]
            d.setdefault("history", []).append({"seq": seq, "slug": slug, "started_at": round(time.time(), 3)})
            self._write(d)
            return True, "ok", seq

    def record_spend(self, seq: int, cost_usd: float, status: str) -> None:
        with self._lock:
            d = self._read()
            d["spent_usd"] = round(float(d.get("spent_usd", 0.0)) + max(0.0, float(cost_usd or 0.0)), 6)
            for item in d.get("history", []):
                if item.get("seq") == seq:
                    item["cost_usd"] = round(float(cost_usd or 0.0), 6)
                    item["status"] = status
                    item["ended_at"] = round(time.time(), 3)
            self._write(d)

    def stats(self) -> dict[str, Any]:
        d = self._read()
        return {
            "spawned": d.get("spawned", 0),
            "max_subagents": d.get("max_subagents", 10),
            "spent_usd": d.get("spent_usd", 0.0),
            "max_total_cost_usd": d.get("max_total_cost_usd", 0.50),
        }


class PersistentProjectLedger:
    """Cross-session persistent ledger for Hypotheses, Verified findings, Refuted items, and covered shards."""

    _lock = threading.Lock()

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            if not self.path.exists():
                self._write({
                    "updated_at": round(time.time(), 3),
                    "covered_shards": [],
                    "hypotheses": [],
                    "verified": [],
                    "refuted": [],
                    "subagent_runs": [],
                })

    def load(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {
                "updated_at": round(time.time(), 3),
                "covered_shards": [],
                "hypotheses": [],
                "verified": [],
                "refuted": [],
                "subagent_runs": [],
            }

    def _write(self, data: dict[str, Any]) -> None:
        data["updated_at"] = round(time.time(), 3)
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def record_subagent_outcome(
        self,
        *,
        sub_id: str,
        role: str,
        scope: str,
        status: str,
        turns: int,
        input_tokens: int,
        cached_tokens: int,
        cost_usd: float,
        hypotheses: list[dict[str, Any]] | None = None,
        verified: list[dict[str, Any]] | None = None,
        refuted: list[dict[str, Any]] | None = None,
        shard_id: str | None = None,
    ) -> None:
        with self._lock:
            d = self.load()
            if shard_id and shard_id not in d["covered_shards"]:
                d["covered_shards"].append(shard_id)
            for h in (hypotheses or []):
                h_rec = {**h, "source_subagent": sub_id}
                d["hypotheses"].append(h_rec)
            for v in (verified or []):
                v_rec = {**v, "source_subagent": sub_id}
                d["verified"].append(v_rec)
            for rf in (refuted or []):
                rf_rec = {**rf, "source_subagent": sub_id}
                d["refuted"].append(rf_rec)
            d["subagent_runs"].append({
                "sub_id": sub_id,
                "role": role,
                "scope": scope,
                "status": status,
                "turns": turns,
                "input_tokens": input_tokens,
                "cached_tokens": cached_tokens,
                "cost_usd": round(float(cost_usd or 0.0), 6),
                "ts": round(time.time(), 3),
            })
            self._write(d)


def _extract_subagent_json(text: str) -> dict[str, Any]:
    blocks = re.findall(r"```json\s*(\{[\s\S]*?\})\s*```", text)
    for blk in reversed(blocks):
        try:
            obj = json.loads(blk)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return {}


def _safe_slug(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "_", text.strip())[:28].strip("_")
    return s or "task"


def spawn_subagent_task(
    *,
    goal: str,
    workdir: Path,
    parent_session_dir: Path,
    role: str = "worker",
    files: list[str] | None = None,
    shard_id: str | None = None,
    provider_preset: str = "deepseek",
    model: str | None = None,
    reasoning_effort: str = "medium",
    max_turns: int = 12,
    current_depth: int = 0,
    max_depth: int = 1,
    budget_path: Path | None = None,
    ledger_path: Path | None = None,
    enable_verifier: bool = False,
) -> dict[str, Any]:
    """Run one isolated fresh-context Rill child sub-agent under strict budget & depth governance."""
    if current_depth >= max_depth:
        return {
            "ok": False,
            "blocked": True,
            "reason": f"max sub-agent recursion depth reached (depth={current_depth} >= max_depth={max_depth})",
        }

    meta_dir = Path(parent_session_dir) / "rill_meta"
    budget = SharedBudgetPool(budget_path or (meta_dir / "budget.json"))
    ledger = PersistentProjectLedger(ledger_path or (meta_dir / "ledger.json"))
    slug = _safe_slug(shard_id or role or goal[:20])

    allowed, reason, seq = budget.reserve(slug)
    if not allowed:
        return {"ok": False, "blocked": True, "reason": reason}

    sub_id = f"sub_{seq:03d}_{slug}_{uuid.uuid4().hex[:6]}"
    sub_session = Path(parent_session_dir) / "subagents" / sub_id
    sub_session.mkdir(parents=True, exist_ok=True)

    scope_str = ", ".join(files[:20]) if files else (shard_id or "workspace")
    file_block = ""
    if files:
        file_block = "\nTarget files in scope:\n" + "\n".join(f"- {f}" for f in files) + "\n"

    child_prompt = (
        f"[Sub-Agent Task | role={role} | id={sub_id}]\n"
        f"Goal: {goal}\n"
        f"{file_block}\n"
        "Work directly in the current repository. Separate verified facts from unproven hypotheses. "
        "For fast cross-file caller/guard lookup, you may run `python -m rill.packs.security.tools callers . <symbol>`. "
        "Do NOT generate exploit payloads or weaponized inputs. "
        "End with a strict ```json block using this schema:\n"
        "```json\n"
        '{"summary": "concise 2-3 sentence summary", '
        '"verified": [{"file_path": "rel/path", "trigger_line": 123, "introducing_commit": "40-hex-or-empty", '
        '"cwe": "CWE-xxx", "function": "Fn", "root_cause": "...", "confidence": "high"}], '
        '"hypotheses": [{"file_path": "rel/path", "trigger_line": 123, "function": "Fn", '
        '"suspicion": "...", "next_check": "..."}], '
        '"refuted": [{"location": "file:line", "reason": "why safe/guarded"}]}\n'
        "```"
    )

    # Late import avoids circular dependency with runner.py
    from rill.runner import FeatureConfig, RunSpec, run_agent

    prev_depth = os.environ.get("RILL_DEPTH")
    os.environ["RILL_DEPTH"] = str(current_depth + 1)
    extensions_enabled = os.environ.get("RILL_ENABLE_EXTENSIONS", "1") != "0"
    try:
        spec = RunSpec(
            task=child_prompt,
            workdir=Path(workdir),
            session_dir=sub_session,
            mode="audit",
            provider_preset=provider_preset,
            model=model,
            reasoning_effort=reasoning_effort,
            max_turns=max_turns,
            bash_timeout_s=45,
            sandbox="local",
            enable_extensions=extensions_enabled,
            extensions_prompt=(
                os.environ.get("RILL_EXTENSIONS_PROMPT") or None
                if extensions_enabled
                else None
            ),
            features=FeatureConfig(
                cognitive_state=True,
                coverage_ledger=False,
                stuck_guard=True,
                verifier=enable_verifier,
                tier_router=True,
                enable_subagent=False,  # child stays focused when max_depth=1
            ),
        )
        res = run_agent(spec)
    finally:
        if prev_depth is None:
            os.environ.pop("RILL_DEPTH", None)
        else:
            os.environ["RILL_DEPTH"] = prev_depth

    cost_usd = float(res.get("cost_usd") or 0.0)
    status = str(res.get("status") or "error")
    budget.record_spend(seq, cost_usd, status)

    reply = str(res.get("reply") or "")
    parsed = _extract_subagent_json(reply)
    verified = parsed.get("verified") if isinstance(parsed.get("verified"), list) else []
    hypotheses = parsed.get("hypotheses") if isinstance(parsed.get("hypotheses"), list) else []
    refuted = parsed.get("refuted") if isinstance(parsed.get("refuted"), list) else []
    summary = str(parsed.get("summary") or reply[:500])

    ledger.record_subagent_outcome(
        sub_id=sub_id,
        role=role,
        scope=scope_str,
        status=status,
        turns=int(res.get("turns") or 0),
        input_tokens=int(res.get("input_tokens") or 0),
        cached_tokens=int(res.get("cached_tokens") or 0),
        cost_usd=cost_usd,
        hypotheses=hypotheses,
        verified=verified,
        refuted=refuted,
        shard_id=shard_id,
    )

    return {
        "ok": True,
        "sub_id": sub_id,
        "role": role,
        "shard_id": shard_id,
        "status": status,
        "turns": res.get("turns"),
        "input_tokens": res.get("input_tokens"),
        "cached_tokens": res.get("cached_tokens"),
        "cost_usd": cost_usd,
        "elapsed_s": res.get("elapsed_s"),
        "summary": summary,
        "verified": verified,
        "hypotheses": hypotheses,
        "refuted": refuted,
        "budget": budget.stats(),
    }


def spawn_subagent_batch(
    tasks: list[dict[str, Any]],
    *,
    workdir: Path,
    parent_session_dir: Path,
    provider_preset: str = "deepseek",
    model: str | None = None,
    current_depth: int = 0,
    max_depth: int = 1,
    max_concurrency: int = 3,
    budget_path: Path | None = None,
    ledger_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Run multiple independent sub-agent tasks with provider-aware concurrency control."""
    from rill.config.models import ModelRegistry

    reg = ModelRegistry(workspace=workdir)
    prof = reg.get(model) if model else None
    if prof is None:
        prof = reg.get(provider_preset)
    model_cap = prof.max_concurrency if prof is not None else (
        1 if (provider_preset.lower() in ("bigmodel", "glm") or str(model or "").lower().startswith("glm-")) else max_concurrency
    )
    workers = max(1, min(max_concurrency, model_cap, len(tasks)))
    results: list[dict[str, Any] | None] = [None] * len(tasks)

    if workers == 1:
        for idx, t in enumerate(tasks):
            results[idx] = spawn_subagent_task(
                goal=str(t.get("goal") or ""),
                workdir=workdir,
                parent_session_dir=parent_session_dir,
                role=str(t.get("role") or "scan"),
                files=t.get("files"),
                shard_id=t.get("shard_id"),
                provider_preset=provider_preset,
                model=t.get("model") or model,
                reasoning_effort=str(t.get("reasoning_effort") or "medium"),
                max_turns=int(t.get("max_turns") or 12),
                current_depth=current_depth,
                max_depth=max_depth,
                budget_path=budget_path,
                ledger_path=ledger_path,
                enable_verifier=bool(t.get("enable_verifier", False)),
            )
        return [r for r in results if r is not None]

    with ThreadPoolExecutor(max_workers=workers) as ex:
        fut_map = {}
        for idx, t in enumerate(tasks):
            fut = ex.submit(
                spawn_subagent_task,
                goal=str(t.get("goal") or ""),
                workdir=workdir,
                parent_session_dir=parent_session_dir,
                role=str(t.get("role") or "scan"),
                files=t.get("files"),
                shard_id=t.get("shard_id"),
                provider_preset=provider_preset,
                model=t.get("model") or model,
                reasoning_effort=str(t.get("reasoning_effort") or "medium"),
                max_turns=int(t.get("max_turns") or 12),
                current_depth=current_depth,
                max_depth=max_depth,
                budget_path=budget_path,
                ledger_path=ledger_path,
                enable_verifier=bool(t.get("enable_verifier", False)),
            )
            fut_map[fut] = idx
        for fut in as_completed(fut_map):
            idx = fut_map[fut]
            try:
                results[idx] = fut.result()
            except Exception as exc:
                results[idx] = {"ok": False, "error": str(exc)}
    return [r for r in results if r is not None]


class SubAgentCoordinatorModule:
    """Exposes emergent sub-agent spawning to the parent agent via bash (`python -m rill.packs.security.subagent_cli`)."""

    def __init__(
        self,
        session_dir: Path,
        *,
        provider_preset: str,
        model: str,
        max_subagents: int = 8,
        max_total_cost_usd: float | None = 0.40,
        max_depth: int = 1,
        max_concurrency: int = 3,
        budget_path: Path | None = None,
        ledger_path: Path | None = None,
    ) -> None:
        self.session_dir = Path(session_dir).resolve()
        self.meta_dir = self.session_dir / "rill_meta"
        self.meta_dir.mkdir(parents=True, exist_ok=True)
        self.budget_path = Path(budget_path).resolve() if budget_path else (self.meta_dir / "budget.json")
        self.ledger_path = Path(ledger_path).resolve() if ledger_path else (self.meta_dir / "ledger.json")
        self.budget = SharedBudgetPool(
            self.budget_path,
            max_subagents=max_subagents,
            max_total_cost_usd=max_total_cost_usd,
        )
        self.ledger = PersistentProjectLedger(self.ledger_path)
        self.provider_preset = provider_preset
        self.model = model
        self.max_depth = max_depth
        self.max_concurrency = max_concurrency

    def env_vars(self) -> dict[str, str]:
        return {
            "RILL_PARENT_SESSION": str(self.session_dir),
            "RILL_META_DIR": str(self.meta_dir),
            "RILL_SUBAGENT_PROVIDER": self.provider_preset,
            "RILL_SUBAGENT_MODEL": self.model,
            "RILL_DEPTH": os.environ.get("RILL_DEPTH", "0"),
            "RILL_MAX_DEPTH": str(self.max_depth),
            "RILL_MAX_CONCURRENCY": str(self.max_concurrency),
            "RILL_BUDGET_FILE": str(self.budget_path),
            "RILL_LEDGER_FILE": str(self.ledger_path),
        }

    def prompt_addon(self) -> str:
        st = self.budget.stats()
        cap = st.get("max_total_cost_usd")
        cap_label = "unlimited" if cap is None else f"${float(cap):.2f}"
        return (
            "\n\nAudit toolkit & emergent sub-agents (`python -m rill.packs.security.tools`): "
            "On any large codebase (40+ source files), prefer these 1-line commands over manual `find`/`du`/`grep -r` "
            "so your context stays clean and scanning runs in parallel:\n"
            "- `python -m rill.packs.security.tools map <dir>` — 0-token attack-surface radar, hotspot files & shard IDs (S01..).\n"
            "- `python -m rill.packs.security.tools scan <dir> --shards 3` — parallel fresh-context scan sub-agents; appends findings to `$RILL_LEDGER_FILE`.\n"
            "- `python -m rill.packs.security.tools verify <dir> --top 3` (or `--target path/file.cpp:123`) — Tier-2 skeptical verification + `git blame`.\n"
            "- `python -m rill.packs.security.tools callers <dir> <symbol>` — 0-token cross-file definitions, callers & nearby guards.\n"
            "- `python -m rill.packs.security.tools trace <dir> <file:line>` — 0-token enclosing function, cross-file callers & offline `git blame -w -C -C` / `-L` provenance.\n"
            "- `python -m rill.packs.security.tools ledger` — inspect accumulated findings in `$RILL_LEDGER_FILE`.\n"
            f"Governance: max {st['max_subagents']} sub-agents, shared cost cap {cap_label}. "
            "Run `scan`/`verify` in the foreground (never `nohup`/`&`) and omit `timeout_s` (a 300s sub-agent timeout is applied automatically; "
            "if a batch ever times out, run `python -m rill.packs.security.tools ledger` to harvest completed sub-agent results). "
            "Custom batches are also available via `python -m rill.packs.security.subagent_cli --batch -`. Skip sub-agents on small tasks."
        )


class ReadOnlySecurityToolsModule:
    """Exposes 0-token static security tools (`map`, `callers`, `ledger`) when native `team` owns delegation."""

    def __init__(self, session_dir: Path, *, ledger_path: Path | None = None) -> None:
        self.session_dir = Path(session_dir).resolve()
        self.meta_dir = self.session_dir / "rill_meta"
        self.meta_dir.mkdir(parents=True, exist_ok=True)
        self.ledger_path = Path(ledger_path).resolve() if ledger_path else (self.meta_dir / "ledger.json")
        self.ledger = PersistentProjectLedger(self.ledger_path)

    def env_vars(self) -> dict[str, str]:
        return {
            "RILL_META_DIR": str(self.meta_dir),
            "RILL_LEDGER_FILE": str(self.ledger_path),
        }

    def prompt_addon(self) -> str:
        return (
            "\n\nStatic security analysis toolkit (`python -m rill.packs.security.tools`): "
            "Use these 0-token deterministic commands instead of blind `find`/`grep -r` (delegate parallel work via the native `team` tool):\n"
            "- `python -m rill.packs.security.tools map <dir>` — 0-token attack-surface radar, hotspot files & shard IDs (S01..).\n"
            "- `python -m rill.packs.security.tools callers <dir> <symbol>` — 0-token cross-file definitions, callers & nearby guards.\n"
            "- `python -m rill.packs.security.tools trace <dir> <file:line>` — 0-token enclosing function, cross-file callers & offline `git blame -w -C -C` / `-L` provenance.\n"
            "- `python -m rill.packs.security.tools ledger` — inspect accumulated findings in `$RILL_LEDGER_FILE`."
        )
