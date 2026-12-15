"""Lightweight Dual-Layer Exploration Graph & Revisable Memory (L1 Core Mechanism).

Zero external DB required (file/JSON backed, thread-safe atomic writes).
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
       children of open/active intents/hypotheses stay hot; settled dead-ends fold cleanly
       into a traceable `digest` node with `covers` edges.

Note: Memory starts as a file/JSONL + query API (not yet a native model tool) per the v1.0
plan, keeping the native tool surface minimal until semantics stabilize.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any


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
        with self._lock:
            if not self.path.exists():
                self._write({
                    "version": 1,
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

    def _read(self) -> dict[str, Any]:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _write(self, data: dict[str, Any]) -> None:
        tmp = self.path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def load(self) -> dict[str, Any]:
        with self._lock:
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
        with self._lock:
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
        with self._lock:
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
        with self._lock:
            data = self._read()
            data.setdefault("nodes", {})[nid] = node
            self._write(data)
        return node

    def add_edge(self, src_id: str, rel: str, dst_id: str) -> dict[str, Any]:
        edge = {"from": src_id, "rel": rel, "to": dst_id, "ts": round(time.time(), 3)}
        with self._lock:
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
        with self._lock:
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

    def compute_hot_set(self) -> set[str]:
        """Nodes reachable upstream from any open/running intent or hypothesis, plus their direct children."""
        data = self.load()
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
            return n.get("kind") in ("intent", "hypothesis") and n.get("state") in ("open", "running", "active")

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

    def fold_cold_nodes(self, *, min_block_size: int = 2) -> dict[str, Any] | None:
        """Fold cold settled intents/facts/refuted nodes into a deterministic traceable digest node."""
        hot = self.compute_hot_set()
        with self._lock:
            data = self._read()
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

            digest_id = f"dig-{uuid.uuid4().hex[:8]}"
            now_ts = round(time.time(), 3)
            bullet_lines = [f"- [{n['kind']}:{n['id']}] {n['summary'][:140]}" for n in cold_candidates]
            digest_node = {
                "id": digest_id,
                "kind": "digest",
                "summary": f"Folded {len(cold_candidates)} cold settled nodes:\n" + "\n".join(bullet_lines),
                "state": "active",
                "scope": "global",
                "source": "cold_folder",
                "assumptions": [],
                "counter_examples": [],
                "evidence_ids": [],
                "metadata": {"covered_count": len(cold_candidates)},
                "stale": False,
                "created_at": now_ts,
                "last_verified_at": now_ts,
            }
            nodes[digest_id] = digest_node
            for n in cold_candidates:
                edges.append({"from": digest_id, "rel": "covers", "to": n["id"], "ts": now_ts})
            self._write(data)
            return digest_node

    def summary(self) -> dict[str, Any]:
        """Return compact counts of nodes, superseded entries, edges, and evidence snapshots."""
        data = self.load()
        nodes = list((data.get("nodes") or {}).values())
        return {
            "total_nodes": len(nodes),
            "active_nodes": sum(1 for n in nodes if n.get("state") not in ("superseded", "invalidated")),
            "superseded_nodes": sum(1 for n in nodes if n.get("state") == "superseded"),
            "edges": len(data.get("edges") or []),
            "evidence_count": len(data.get("evidence") or {}),
            "hot_count": len(self.compute_hot_set()),
        }
