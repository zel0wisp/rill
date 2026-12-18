"""Lightweight Dual-Layer Exploration Graph, Shared Blackboard & Revisable Memory (L1 Core).

Zero external DB required (file/JSON backed, cross-process file-locked atomic writes).
Unifies two distinct layers:
  1. Immutable Evidence Layer (`evidence`): SHA-256 content-hashed file/output snapshots
     with `check_freshness(workspace)` so linked findings automatically mark `stale` if
     underlying source files change.
  2. Exploration & Experience Graph (`nodes` + `edges`):
     - Nodes: `goal | intent | fact | hypothesis | finding | refuted | lesson | tool_artifact | digest`
     - Edges: `derived_from | proves | refutes | supersedes | covers`
     - Revisable Memory (Layer 5 error correction): every `lesson` / `fact` tracks `source`,
       `scope`, `assumptions`, `counter_examples`, `last_verified_at`, and `status`
       (`active | superseded | invalidated`). Superseded premises never masquerade as active truth.
     - Pure Hot/Cold Graph Folding (adapted from ARTEX `coldgraph.go`): ancestors & direct
       children of open/active intents/hypotheses and active findings stay hot; settled dead-ends
       age via `cold_since_round` and fold cleanly into a traceable `digest` node with `covers`
       edges without ever deleting raw evidence.
     - Native `blackboard` structured tool (`allowed_in_settlement=True`): single static schema
       shared across parent, teammates, and campaign waves so progress persists cleanly even
       under fresh contexts or Settlement wrap-up.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator

from rill.core.events import _cross_process_file_lock
from rill.core.tool_meta import ToolMeta


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


class ExplorationGraphStore:
    """Thread-safe dual-layer evidence + exploration graph + revisable memory store."""

    _locks_guard = threading.Lock()
    _path_locks: dict[str, threading.Lock] = {}

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = self._get_lock(self.path)
        self._lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        with self._exclusive():
            if not self.path.exists():
                self._write({
                    "version": 1,
                    "round_no": 0,
                    "evidence": {},
                    "nodes": {},
                    "edges": [],
                })

    @classmethod
    def _get_lock(cls, path: Path) -> threading.Lock:
        key = str(path.resolve())
        with cls._locks_guard:
            if key not in cls._path_locks:
                cls._path_locks[key] = threading.Lock()
            return cls._path_locks[key]

    @contextlib.contextmanager
    def _exclusive(self) -> Iterator[None]:
        with self._lock:
            with _cross_process_file_lock(self._lock_path):
                yield

    def _read(self) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(5):
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("version", 1)
                    data.setdefault("round_no", 0)
                    data.setdefault("evidence", {})
                    data.setdefault("nodes", {})
                    data.setdefault("edges", [])
                    return data
            except (PermissionError, OSError, json.JSONDecodeError) as exc:
                last_exc = exc
                time.sleep(0.02 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
        return {"version": 1, "round_no": 0, "evidence": {}, "nodes": {}, "edges": []}

    def _write(self, data: dict[str, Any]) -> None:
        payload = json.dumps(data, indent=2, ensure_ascii=False)
        tmp = self.path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        last_exc: Exception | None = None
        for attempt in range(5):
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError as exc:
                last_exc = exc
                time.sleep(0.02 * (attempt + 1))
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if last_exc is not None:
            raise last_exc

    def load(self) -> dict[str, Any]:
        with self._exclusive():
            return self._read()

    # ---- Layer 1: Content-Hashed Immutable Evidence ----

    def record_evidence(
        self,
        *,
        kind: str,  # "file_excerpt" | "command_output" | "artifact"
        summary: str,
        rel_path: str | None = None,
        line_range: str | None = None,
        workspace: Path | None = None,
        raw_text: str | None = None,
        actor: str = "agent",
    ) -> dict[str, Any]:
        sha = ""
        size = 0
        if rel_path and workspace is not None:
            fp = (Path(workspace) / rel_path).resolve()
            if fp.is_file():
                sha = _sha256_file(fp)
                size = fp.stat().st_size
        if not sha and raw_text is not None:
            sha = _sha256_text(raw_text)
            size = len(raw_text.encode("utf-8", errors="replace"))

        ev_id = f"ev-{uuid.uuid4().hex[:10]}"
        rec = {
            "evidence_id": ev_id,
            "kind": kind,
            "rel_path": rel_path,
            "line_range": line_range,
            "sha256": sha,
            "size_bytes": size,
            "summary": summary,
            "actor": actor,
            "created_at": round(time.time(), 3),
            "stale": False,
        }
        with self._exclusive():
            data = self._read()
            # Deduplicate identical (rel_path, line_range, sha256) snapshots when sha is non-empty
            if sha:
                for existing in data.get("evidence", {}).values():
                    if (
                        existing.get("rel_path") == rel_path
                        and existing.get("line_range") == line_range
                        and existing.get("sha256") == sha
                    ):
                        return existing
            data.setdefault("evidence", {})[ev_id] = rec
            self._write(data)
        return rec

    def check_evidence_freshness(self, workspace: Path) -> dict[str, Any]:
        """Re-hash file-backed evidence against workspace; mark changed evidence & dependent findings stale."""
        ws = Path(workspace)
        stale_ev_ids: list[str] = []
        stale_node_ids: list[str] = []
        with self._exclusive():
            data = self._read()
            evidence = data.get("evidence") or {}
            for ev_id, ev in evidence.items():
                rp = ev.get("rel_path")
                old_sha = ev.get("sha256")
                if not rp or not old_sha:
                    continue
                fp = (ws / rp).resolve()
                cur_sha = _sha256_file(fp) if fp.is_file() else ""
                if cur_sha != old_sha:
                    ev["stale"] = True
                    ev["stale_reason"] = "file missing" if not cur_sha else "file content sha256 changed"
                    stale_ev_ids.append(ev_id)
            if stale_ev_ids:
                stale_set = set(stale_ev_ids)
                for nid, node in (data.get("nodes") or {}).items():
                    if any(eid in stale_set for eid in (node.get("evidence_ids") or [])):
                        node["stale"] = True
                        stale_node_ids.append(nid)
                self._write(data)
        return {"stale_evidence_ids": stale_ev_ids, "stale_node_ids": stale_node_ids}

    # ---- Layer 2: Exploration Graph & Revisable Experience ----

    def add_node(
        self,
        *,
        kind: str,
        summary: str,
        state: str = "active",  # active | open | running | settled | proved | refuted | superseded | invalidated
        scope: str = "global",
        source: str = "agent",
        assumptions: list[str] | None = None,
        evidence_ids: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        node_id: str | None = None,
    ) -> dict[str, Any]:
        nid = node_id or f"{kind[:3]}-{uuid.uuid4().hex[:8]}"
        now_ts = round(time.time(), 3)
        node = {
            "id": nid,
            "kind": kind,
            "summary": summary,
            "state": state,
            "scope": scope,
            "source": source,
            "assumptions": list(assumptions or []),
            "counter_examples": [],
            "evidence_ids": list(evidence_ids or []),
            "metadata": dict(metadata or {}),
            "stale": False,
            "created_at": now_ts,
            "last_verified_at": now_ts,
        }
        with self._exclusive():
            data = self._read()
            data.setdefault("nodes", {})[nid] = node
            self._write(data)
        return node

    def update_node(
        self,
        node_id: str,
        *,
        state: str | None = None,
        summary: str | None = None,
        evidence_ids: list[str] | None = None,
        metadata_patch: dict[str, Any] | None = None,
        counter_example: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        """Update an existing exploration graph node in place (state transitions, extra evidence, notes)."""
        with self._exclusive():
            data = self._read()
            nodes = data.get("nodes") or {}
            node = nodes.get(node_id)
            if not node:
                raise KeyError(f"node {node_id!r} not found")
            now_ts = round(time.time(), 3)
            if state is not None and state.strip():
                node["state"] = state.strip()
            if summary is not None and summary.strip():
                node["summary"] = summary.strip()
            if source is not None and source.strip():
                node["source"] = source.strip()
            if evidence_ids:
                existing = list(node.get("evidence_ids") or [])
                for eid in evidence_ids:
                    if eid and eid not in existing:
                        existing.append(eid)
                node["evidence_ids"] = existing
            if metadata_patch:
                md = dict(node.get("metadata") or {})
                md.update(metadata_patch)
                node["metadata"] = md
            if counter_example and counter_example.strip():
                node.setdefault("counter_examples", []).append({
                    "ts": now_ts,
                    "detail": counter_example.strip(),
                })
            node["last_verified_at"] = now_ts
            self._write(data)
            return dict(node)

    def advance_round(self, delta: int = 1) -> int:
        """Advance the blackboard round counter (e.g., across waves or major phases)."""
        with self._exclusive():
            data = self._read()
            nxt = int(data.get("round_no") or 0) + max(1, int(delta))
            data["round_no"] = nxt
            self._write(data)
            return nxt

    def add_edge(self, src_id: str, rel: str, dst_id: str) -> dict[str, Any]:
        edge = {"from": src_id, "rel": rel, "to": dst_id, "ts": round(time.time(), 3)}
        with self._exclusive():
            data = self._read()
            edges = data.setdefault("edges", [])
            if not any(e["from"] == src_id and e["rel"] == rel and e["to"] == dst_id for e in edges):
                edges.append(edge)
                self._write(data)
        return edge

    def supersede_node(
        self,
        *,
        old_id: str,
        new_summary: str,
        counter_example: str,
        assumptions: list[str] | None = None,
        evidence_ids: list[str] | None = None,
        source: str = "agent",
    ) -> dict[str, Any]:
        """Layer-5 Memory Error Correction: replace an outdated lesson/fact with a verified revision."""
        with self._exclusive():
            data = self._read()
            nodes = data.get("nodes") or {}
            old = nodes.get(old_id)
            if not old:
                raise KeyError(f"node {old_id!r} not found")
            now_ts = round(time.time(), 3)
            old["state"] = "superseded"
            old.setdefault("counter_examples", []).append({
                "ts": now_ts,
                "detail": counter_example,
            })
            new_id = f"{old['kind'][:3]}-{uuid.uuid4().hex[:8]}"
            new_node = {
                "id": new_id,
                "kind": old["kind"],
                "summary": new_summary,
                "state": "active",
                "scope": old.get("scope", "global"),
                "source": source,
                "assumptions": list(assumptions or []),
                "counter_examples": [],
                "evidence_ids": list(evidence_ids or []),
                "metadata": {"supersedes": old_id},
                "stale": False,
                "created_at": now_ts,
                "last_verified_at": now_ts,
            }
            nodes[new_id] = new_node
            data.setdefault("edges", []).append({
                "from": new_id,
                "rel": "supersedes",
                "to": old_id,
                "ts": now_ts,
            })
            self._write(data)
            return new_node

    def query_memory(
        self,
        *,
        query: str = "",
        scope: str | None = None,
        kinds: tuple[str, ...] = ("lesson", "fact", "finding", "tool_artifact"),
        include_superseded: bool = False,
    ) -> list[dict[str, Any]]:
        """Query candidate experiences strictly scoped to avoid wrong cross-project/vendor transfer."""
        data = self.load()
        pat = re.compile(re.escape(query), re.I) if query.strip() else None
        out: list[dict[str, Any]] = []
        for node in (data.get("nodes") or {}).values():
            if kinds and node.get("kind") not in kinds:
                continue
            if not include_superseded and node.get("state") in ("superseded", "invalidated"):
                continue
            if scope is not None and node.get("scope") != scope:
                continue
            if pat is not None:
                blob = f"{node.get('summary', '')} {' '.join(node.get('assumptions') or [])}"
                if not pat.search(blob):
                    continue
            out.append(node)
        out.sort(key=lambda n: float(n.get("last_verified_at") or 0.0), reverse=True)
        return out

    # ---- Pure Hot/Cold Graph Folding (adapted from ARTEX coldgraph.go) ----

    @staticmethod
    def _compute_hot_set_from_data(data: dict[str, Any]) -> set[str]:
        nodes = data.get("nodes") or {}
        edges = [e for e in (data.get("edges") or []) if e.get("rel") != "covers"]

        parents: dict[str, list[str]] = {}
        children: dict[str, list[str]] = {}
        for e in edges:
            u, v = e.get("from"), e.get("to")
            if u in nodes and v in nodes:
                children.setdefault(u, []).append(v)
                parents.setdefault(v, []).append(u)

        def _is_live(n: dict[str, Any]) -> bool:
            kind = n.get("kind")
            state = n.get("state")
            if kind in ("intent", "hypothesis") and state in ("open", "running", "active"):
                return True
            if kind == "finding" and state in ("active", "open", "proved", "confirmed"):
                return True
            return False

        hot: set[str] = set()
        stack = [nid for nid, n in nodes.items() if _is_live(n)]
        while stack:
            cur = stack.pop()
            if cur in hot:
                continue
            hot.add(cur)
            for p in parents.get(cur, []):
                if p not in hot:
                    stack.append(p)
        for nid, n in nodes.items():
            if _is_live(n):
                for c in children.get(nid, []):
                    hot.add(c)
        return hot

    def compute_hot_set(self) -> set[str]:
        """Nodes reachable upstream from any live intent/hypothesis/finding, plus their direct children."""
        return self._compute_hot_set_from_data(self.load())

    @staticmethod
    def _fold_candidates_in_data(
        data: dict[str, Any],
        candidates: list[dict[str, Any]],
    ) -> dict[str, Any]:
        nodes = data.setdefault("nodes", {})
        edges = data.setdefault("edges", [])
        digest_id = f"dig-{uuid.uuid4().hex[:8]}"
        now_ts = round(time.time(), 3)
        bullet_lines = [f"- [{n['kind']}:{n['id']}] {str(n.get('summary') or '')[:140]}" for n in candidates]
        digest_node = {
            "id": digest_id,
            "kind": "digest",
            "summary": f"Folded {len(candidates)} cold settled nodes:\n" + "\n".join(bullet_lines),
            "state": "active",
            "scope": "global",
            "source": "cold_folder",
            "assumptions": [],
            "counter_examples": [],
            "evidence_ids": [],
            "metadata": {
                "covered_count": len(candidates),
                "covered_ids": [n["id"] for n in candidates],
                "folded_at_round": int(data.get("round_no") or 0),
            },
            "stale": False,
            "created_at": now_ts,
            "last_verified_at": now_ts,
        }
        nodes[digest_id] = digest_node
        for n in candidates:
            edges.append({"from": digest_id, "rel": "covers", "to": n["id"], "ts": now_ts})
        return digest_node

    def fold_cold_nodes(self, *, min_block_size: int = 2) -> dict[str, Any] | None:
        """Fold cold settled intents/facts/refuted nodes immediately into a deterministic traceable digest node."""
        with self._exclusive():
            data = self._read()
            hot = self._compute_hot_set_from_data(data)
            nodes = data.get("nodes") or {}
            edges = data.setdefault("edges", [])
            already_covered = {e["to"] for e in edges if e.get("rel") == "covers"}

            cold_candidates = [
                n
                for nid, n in nodes.items()
                if nid not in hot
                and nid not in already_covered
                and n.get("kind") in ("intent", "fact", "refuted")
                and n.get("state") in ("settled", "refuted", "done", "closed")
            ]
            if len(cold_candidates) < max(1, int(min_block_size)):
                return None

            digest_node = self._fold_candidates_in_data(data, cold_candidates)
            self._write(data)
            return digest_node

    def maintain_and_fold(
        self,
        *,
        min_cold_rounds: int = 2,
        min_block_size: int = 2,
        force: bool = False,
    ) -> dict[str, Any]:
        """ARTEX-style Hot/Cold lifecycle maintenance.

        Stamps `cold_since_round` on inactive settled/refuted nodes, clears it if a node
        re-enters the hot set, and deterministically folds nodes cold for >= `min_cold_rounds`
        into a compact `digest` node (preserving all raw evidence and covered nodes on disk).
        """
        with self._exclusive():
            data = self._read()
            round_no = int(data.get("round_no") or 0)
            hot = self._compute_hot_set_from_data(data)
            nodes = data.get("nodes") or {}
            edges = data.setdefault("edges", [])
            already_covered = {e["to"] for e in edges if e.get("rel") == "covers"}

            mutated = False
            eligible: list[dict[str, Any]] = []
            for nid, n in nodes.items():
                md = n.setdefault("metadata", {})
                if nid in hot:
                    if "cold_since_round" in md:
                        del md["cold_since_round"]
                        mutated = True
                    continue
                if nid in already_covered:
                    continue
                if n.get("kind") not in ("intent", "fact", "refuted"):
                    continue
                if n.get("state") not in ("settled", "refuted", "done", "closed"):
                    continue
                if "cold_since_round" not in md:
                    md["cold_since_round"] = round_no
                    mutated = True
                cold_age = round_no - int(md.get("cold_since_round", round_no))
                if force or cold_age >= max(0, int(min_cold_rounds)):
                    eligible.append(n)

            digest_node: dict[str, Any] | None = None
            if len(eligible) >= max(1, int(min_block_size)):
                digest_node = self._fold_candidates_in_data(data, eligible)
                mutated = True

            if mutated:
                self._write(data)

            return {
                "round_no": round_no,
                "hot_count": len(hot),
                "folded_count": len(eligible) if digest_node else 0,
                "digest_id": digest_node["id"] if digest_node else None,
            }

    def render_blackboard_digest(self, *, max_chars: int = 2800) -> str:
        """Render a compact, deterministic Hot+Folded Blackboard Digest for wave/teammate injection."""
        data = self.load()
        nodes = data.get("nodes") or {}
        if not nodes:
            return ""
        edges = data.get("edges") or []
        evidence = data.get("evidence") or {}
        covered_ids = {e["to"] for e in edges if e.get("rel") == "covers"}

        def _ev_tag(n: dict[str, Any]) -> str:
            refs: list[str] = []
            for eid in (n.get("evidence_ids") or [])[:2]:
                ev = evidence.get(eid)
                if ev and ev.get("rel_path"):
                    loc = f"{ev['rel_path']}:{ev['line_range']}" if ev.get("line_range") else str(ev["rel_path"])
                    refs.append(loc)
            return f" [{', '.join(refs)}]" if refs else ""

        active_nodes = [
            n for n in nodes.values()
            if n.get("state") not in ("superseded", "invalidated")
        ]
        active_nodes.sort(key=lambda n: float(n.get("last_verified_at") or n.get("created_at") or 0.0), reverse=True)

        findings = [n for n in active_nodes if n.get("kind") == "finding"]
        frontier = [
            n for n in active_nodes
            if n.get("kind") in ("intent", "hypothesis") and n.get("state") in ("open", "running", "active")
        ]
        settled_uncovered = [
            n for n in active_nodes
            if n["id"] not in covered_ids
            and (
                n.get("kind") in ("fact", "refuted")
                or (n.get("kind") in ("intent", "hypothesis") and n.get("state") in ("settled", "refuted", "done", "closed"))
            )
        ]
        digests = [n for n in active_nodes if n.get("kind") == "digest"]
        lessons = [n for n in active_nodes if n.get("kind") == "lesson"]

        lines: list[str] = [
            f"[Shared Blackboard Digest | round={int(data.get('round_no') or 0)} | "
            f"findings={len(findings)} | open_frontier={len(frontier)} | "
            f"covered_or_refuted={len(settled_uncovered) + len(covered_ids)} | digests={len(digests)}]"
        ]

        def _append_section(title: str, items: list[dict[str, Any]], cap: int, line_limit: int = 160) -> None:
            if not items:
                return
            lines.append(f"{title}:")
            for n in items[:cap]:
                stale = " (STALE)" if n.get("stale") else ""
                src = f" by={n.get('source')}" if n.get("source") and n.get("source") != "agent" else ""
                summary_one = " ".join(str(n.get("summary") or "").split())[:line_limit]
                lines.append(f"- [{n['id']} {n['kind']}:{n['state']}{stale}{src}] {summary_one}{_ev_tag(n)}")
            if len(items) > cap:
                lines.append(f"  ... (+{len(items) - cap} more; use blackboard action='read')")

        _append_section("Findings", findings, cap=8, line_limit=180)
        _append_section("Active Frontier (In Progress / Open)", frontier, cap=8, line_limit=160)
        _append_section("Covered / Refuted (Avoid Redundant Work)", settled_uncovered, cap=10, line_limit=140)
        _append_section("Folded History Digests", digests, cap=4, line_limit=220)
        _append_section("Active Lessons", lessons, cap=5, line_limit=150)

        rendered = "\n".join(lines)
        if len(rendered) > max_chars:
            rendered = rendered[: max(200, max_chars - 64)].rstrip() + "\n... [truncated; use blackboard action='read']"
        return rendered

    def summary(self) -> dict[str, Any]:
        """Return compact counts of nodes, superseded entries, edges, and evidence snapshots."""
        data = self.load()
        nodes = list((data.get("nodes") or {}).values())
        return {
            "round_no": int(data.get("round_no") or 0),
            "total_nodes": len(nodes),
            "active_nodes": sum(1 for n in nodes if n.get("state") not in ("superseded", "invalidated")),
            "findings": sum(1 for n in nodes if n.get("kind") == "finding" and n.get("state") not in ("superseded", "invalidated")),
            "refuted": sum(1 for n in nodes if (n.get("kind") == "refuted" or n.get("state") == "refuted")),
            "digests": sum(1 for n in nodes if n.get("kind") == "digest"),
            "superseded_nodes": sum(1 for n in nodes if n.get("state") == "superseded"),
            "edges": len(data.get("edges") or []),
            "evidence_count": len(data.get("evidence") or {}),
            "hot_count": len(self._compute_hot_set_from_data(data)),
        }


# ---- Native `blackboard` Structured Tool (L1 Core) ----

_VALID_NODE_KINDS = ("intent", "fact", "hypothesis", "finding", "refuted", "lesson", "tool_artifact")
_VALID_NODE_STATES = ("active", "open", "running", "settled", "proved", "confirmed", "refuted", "done", "closed")
_VALID_EDGE_RELS = ("derived_from", "proves", "refutes", "supersedes", "covers")


def blackboard_tool_spec() -> dict[str, Any]:
    """Static JSON schema for the native `blackboard` shared memory & exploration graph tool."""
    return {
        "type": "function",
        "name": "blackboard",
        "description": (
            "Shared persistent exploration graph & revisable blackboard across waves and teammates. "
            "Use to coordinate discoveries across teammates or multi-wave sessions; in a finished single-agent run with no teammates, emit your final report directly without an extra blackboard-only turn. "
            "action='read' inspects current findings/frontier/refuted paths; "
            "action='record' persists one node OR a batch via `items=[...]` (prefer `items` for multiple entries in one call); "
            "action='update' transitions a node's state or attaches evidence; "
            "action='supersede' replaces an outdated lesson/fact with a counter-example; "
            "action='fold' compresses cold settled nodes into a compact digest."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["read", "record", "update", "supersede", "fold"],
                    "description": "Blackboard operation.",
                },
                "kind": {
                    "type": "string",
                    "enum": list(_VALID_NODE_KINDS),
                    "description": "Node kind for action='record' or optional filter for action='read'.",
                },
                "state": {
                    "type": "string",
                    "enum": list(_VALID_NODE_STATES),
                    "description": "Node state for action='record' or 'update'.",
                },
                "node_id": {
                    "type": "string",
                    "description": "Target node ID for action='update' or 'supersede'.",
                },
                "summary": {
                    "type": "string",
                    "description": "Concise, concrete description of the finding, hypothesis, covered area, refutation, or lesson.",
                },
                "scope": {
                    "type": "string",
                    "description": "Optional scope tag (e.g. module/subdir/repo name; default 'global').",
                },
                "assumptions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional assumptions attached to a lesson or hypothesis.",
                },
                "counter_example": {
                    "type": "string",
                    "description": "Evidence/counter-example explaining why an old node is superseded or refuted.",
                },
                "file_path": {
                    "type": "string",
                    "description": "Optional workspace-relative file path to hash & link as immutable SHA-256 evidence.",
                },
                "line_range": {
                    "type": "string",
                    "description": "Optional line or range (e.g. '181' or '175-192') paired with file_path.",
                },
                "parent_id": {
                    "type": "string",
                    "description": "Optional parent node ID to link from on action='record'.",
                },
                "rel": {
                    "type": "string",
                    "enum": list(_VALID_EDGE_RELS),
                    "description": "Optional edge relation when parent_id is given (default 'derived_from').",
                },
                "query": {
                    "type": "string",
                    "description": "Optional keyword filter for action='read'.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Optional max matching nodes (1-30) for action='read' with filters.",
                },
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {"type": "string", "enum": list(_VALID_NODE_KINDS)},
                            "state": {"type": "string", "enum": list(_VALID_NODE_STATES)},
                            "summary": {"type": "string"},
                            "scope": {"type": "string"},
                            "file_path": {"type": "string"},
                            "line_range": {"type": "string"},
                            "assumptions": {"type": "array", "items": {"type": "string"}},
                            "parent_id": {"type": "string"},
                            "rel": {"type": "string", "enum": list(_VALID_EDGE_RELS)},
                        },
                        "required": ["summary"],
                        "additionalProperties": False,
                    },
                    "description": "Batch mode for action='record': up to 16 entries persisted in a single call.",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    }


def blackboard_tool_meta() -> ToolMeta:
    return ToolMeta(
        name="blackboard",
        read_only=False,
        can_spawn=False,
        writes_state=True,
        timeout_class="fast",
        consumes_budget=False,
        allowed_in_settlement=True,
    )


def build_blackboard_tool_handler(
    store: ExplorationGraphStore,
    workdir: Path,
    *,
    actor: str = "agent",
    event_bus: Any = None,
) -> Callable[[dict[str, Any], int], str]:
    """Build the native `blackboard` structured tool handler bound to a shared ExplorationGraphStore."""

    ws = Path(workdir).resolve()

    def _safe_rel_path(raw: str | None) -> str | None:
        if not raw or not str(raw).strip():
            return None
        cand = str(raw).strip().replace("\\", "/")
        p = (ws / cand).resolve()
        try:
            rel = p.relative_to(ws).as_posix()
            return rel
        except ValueError:
            return cand

    def _emit(ev_type: str, payload: dict[str, Any]) -> None:
        if event_bus is not None:
            try:
                event_bus.emit(ev_type, actor=actor, payload=payload)
            except Exception:
                pass

    def _handle(args: dict[str, Any], _k: int) -> str:
        action = str(args.get("action") or "").strip().lower()
        if action == "read":
            query = str(args.get("query") or "").strip()
            kind = str(args.get("kind") or "").strip()
            scope = str(args.get("scope") or "").strip() or None
            if query or kind or scope:
                kinds = (kind,) if kind in _VALID_NODE_KINDS else ()
                hits = store.query_memory(query=query, scope=scope, kinds=kinds, include_superseded=False)
                limit = max(1, min(int(args.get("limit") or 15), 30))
                return json.dumps(
                    {
                        "ok": True,
                        "count": len(hits),
                        "nodes": hits[:limit],
                        "summary": store.summary(),
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "ok": True,
                    "summary": store.summary(),
                    "digest": store.render_blackboard_digest(max_chars=3200),
                },
                indent=2,
                ensure_ascii=False,
            )

        if action == "record":
            def _record_one(item: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
                kind = str(item.get("kind") or args.get("kind") or "fact").strip().lower()
                if kind not in _VALID_NODE_KINDS:
                    return None, f"invalid kind {kind!r}; expected one of {_VALID_NODE_KINDS}"
                summary = str(item.get("summary") or "").strip()
                if not summary:
                    return None, "action='record' requires non-empty summary"
                default_state = "refuted" if kind == "refuted" else ("open" if kind in ("intent", "hypothesis") else "active")
                state = str(item.get("state") or args.get("state") or default_state).strip().lower()
                if state not in _VALID_NODE_STATES:
                    state = default_state
                ev_ids: list[str] = []
                rel_path = _safe_rel_path(item.get("file_path"))
                line_range = str(item.get("line_range") or "").strip() or None
                if rel_path:
                    ev = store.record_evidence(
                        kind="file_excerpt",
                        summary=summary[:240],
                        rel_path=rel_path,
                        line_range=line_range,
                        workspace=ws,
                        actor=actor,
                    )
                    ev_ids.append(ev["evidence_id"])
                    _emit("evidence.recorded", {"evidence_id": ev["evidence_id"], "rel_path": rel_path, "line_range": line_range})
                assumptions = [str(x) for x in (item.get("assumptions") or []) if str(x).strip()]
                node = store.add_node(
                    kind=kind,
                    summary=summary,
                    state=state,
                    scope=str(item.get("scope") or args.get("scope") or "global").strip() or "global",
                    source=actor,
                    assumptions=assumptions,
                    evidence_ids=ev_ids,
                    metadata=({"file_path": rel_path, "line_range": line_range} if rel_path else {}),
                )
                parent_id = str(item.get("parent_id") or "").strip()
                if parent_id:
                    rel = str(item.get("rel") or "derived_from").strip().lower()
                    if rel not in _VALID_EDGE_RELS:
                        rel = "derived_from"
                    store.add_edge(parent_id, rel, node["id"])
                _emit("memory.recorded", {"id": node["id"], "kind": kind, "state": state})
                return node, None

            raw_items = args.get("items")
            if isinstance(raw_items, list) and raw_items:
                created: list[dict[str, Any]] = []
                errors: list[str] = []
                for idx, entry in enumerate(raw_items[:16]):
                    if not isinstance(entry, dict):
                        errors.append(f"items[{idx}]: expected object")
                        continue
                    node, err = _record_one(entry)
                    if err:
                        errors.append(f"items[{idx}]: {err}")
                    elif node is not None:
                        created.append(node)
                if not created:
                    return json.dumps({"ok": False, "error": "; ".join(errors) or "no valid items to record"})
                return json.dumps(
                    {"ok": True, "recorded": len(created), "nodes": created, "errors": errors, "summary": store.summary()},
                    indent=2,
                    ensure_ascii=False,
                )

            node, err = _record_one(args)
            if err or node is None:
                return json.dumps({"ok": False, "error": err or "record failed"})
            return json.dumps({"ok": True, "node": node, "summary": store.summary()}, indent=2, ensure_ascii=False)

        if action == "update":
            nid = str(args.get("node_id") or "").strip()
            if not nid:
                return json.dumps({"ok": False, "error": "action='update' requires node_id"})
            ev_ids: list[str] = []
            rel_path = _safe_rel_path(args.get("file_path"))
            line_range = str(args.get("line_range") or "").strip() or None
            if rel_path:
                ev = store.record_evidence(
                    kind="file_excerpt",
                    summary=str(args.get("summary") or f"Updated {nid}")[:240],
                    rel_path=rel_path,
                    line_range=line_range,
                    workspace=ws,
                    actor=actor,
                )
                ev_ids.append(ev["evidence_id"])
            try:
                updated = store.update_node(
                    nid,
                    state=args.get("state"),
                    summary=args.get("summary"),
                    evidence_ids=ev_ids or None,
                    metadata_patch=({"file_path": rel_path, "line_range": line_range} if rel_path else None),
                    counter_example=args.get("counter_example"),
                    source=actor,
                )
            except KeyError as exc:
                return json.dumps({"ok": False, "error": str(exc)})
            _emit("graph.updated", {"id": nid, "state": updated.get("state")})
            return json.dumps({"ok": True, "node": updated}, indent=2, ensure_ascii=False)

        if action == "supersede":
            old_id = str(args.get("node_id") or "").strip()
            summary = str(args.get("summary") or "").strip()
            counter = str(args.get("counter_example") or "").strip()
            if not old_id or not summary or not counter:
                return json.dumps({
                    "ok": False,
                    "error": "action='supersede' requires node_id, summary, and counter_example",
                })
            try:
                new_node = store.supersede_node(
                    old_id=old_id,
                    new_summary=summary,
                    counter_example=counter,
                    assumptions=[str(x) for x in (args.get("assumptions") or []) if str(x).strip()],
                    source=actor,
                )
            except KeyError as exc:
                return json.dumps({"ok": False, "error": str(exc)})
            _emit("memory.superseded", {"old_id": old_id, "new_id": new_node["id"]})
            return json.dumps({"ok": True, "node": new_node}, indent=2, ensure_ascii=False)

        if action == "fold":
            res = store.maintain_and_fold(min_cold_rounds=0, min_block_size=2, force=True)
            _emit("graph.updated", {"action": "fold", **res})
            return json.dumps({"ok": True, **res, "summary": store.summary()}, indent=2, ensure_ascii=False)

        return json.dumps({"ok": False, "error": f"unsupported blackboard action: {action!r}"})

    return _handle
