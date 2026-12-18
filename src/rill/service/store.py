"""Persistent task registry, event reader, and Dual-Graph DTO builder (`~/.rill/tasks/`)."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from rill.core.events import _cross_process_file_lock

from rill.config.settings import get_rill_home
from rill.core.events import RillEvent, read_events_jsonl
from rill.core.goal import GoalStore
from rill.core.graph_memory import ExplorationGraphStore
from rill.core.lifecycle import TaskLifecycleStore, TaskRecord


def _atomic_write_json(path: Path, data: Any) -> None:
    from rill.core.fs import write_json_atomic

    write_json_atomic(path, data, indent=2)


def _read_json_safe(path: Path) -> dict[str, Any]:
    from rill.core.fs import read_json_retry

    data = read_json_retry(path, default={})
    return data if isinstance(data, dict) else {}


class TaskRegistryStore:
    """Indexes tasks across runs/campaigns and builds unified snapshots & Dual-Graph DTOs."""

    def __init__(self, *, home: Path | None = None) -> None:
        self.home = Path(home) if home is not None else get_rill_home()
        self.tasks_root = self.home / "tasks"
        self.index_path = self.tasks_root / "index.json"
        self._lock = threading.Lock()

    def _load_index_locked(self) -> dict[str, Any]:
        data = _read_json_safe(self.index_path)
        if not isinstance(data.get("tasks"), dict):
            data["tasks"] = {}
        return data

    def register(
        self,
        record: TaskRecord,
        *,
        state_path: Path,
        events_path: Path,
        goal_path: Path | None = None,
        memory_path: Path | None = None,
    ) -> dict[str, Any]:
        resolved_state = str(Path(state_path).resolve())
        entry = {
            "task_id": record.task_id,
            "kind": record.kind,
            "interaction_mode": record.interaction_mode,
            "source_chat_id": record.source_chat_id,
            "title": record.title,
            "objective": record.objective,
            "status": record.status,
            "status_reason": record.status_reason,
            "profile": record.profile,
            "provider_alias": record.provider_alias,
            "model_id": record.model_id,
            "workdir": record.workdir,
            "session_dir": record.session_dir,
            "state_path": resolved_state,
            "events_path": str(Path(events_path).resolve()),
            "goal_path": str(Path(goal_path).resolve()) if goal_path else None,
            "memory_path": str(Path(memory_path).resolve()) if memory_path else None,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
        }
        with self._lock, _cross_process_file_lock(self.index_path.with_suffix(".lock")):
            idx = self._load_index_locked()
            for existing_id, existing_entry in idx["tasks"].items():
                if existing_id != record.task_id and isinstance(existing_entry, dict):
                    if existing_entry.get("state_path") == resolved_state:
                        raise ValueError(
                            f"State path {resolved_state} is already registered to task {existing_id!r}; "
                            "refusing to bind multiple task IDs to the same task_state.json."
                        )
            idx["tasks"][record.task_id] = entry
            _atomic_write_json(self.index_path, idx)
        return entry

    def unregister(self, task_id: str) -> bool:
        with self._lock, _cross_process_file_lock(self.index_path.with_suffix(".lock")):
            idx = self._load_index_locked()
            existed = idx["tasks"].pop(task_id, None) is not None
            if existed:
                _atomic_write_json(self.index_path, idx)
            return existed

    def sync_record(self, record: TaskRecord) -> None:
        with self._lock, _cross_process_file_lock(self.index_path.with_suffix(".lock")):
            idx = self._load_index_locked()
            cur = idx["tasks"].get(record.task_id)
            if not isinstance(cur, dict):
                return
            cur["title"] = record.title or cur.get("title", "")
            cur["objective"] = record.objective
            cur["status"] = record.status
            cur["status_reason"] = record.status_reason
            cur["updated_at"] = record.updated_at
            cur["model_id"] = record.model_id or cur.get("model_id", "")
            cur["provider_alias"] = record.provider_alias or cur.get("provider_alias", "")
            _atomic_write_json(self.index_path, idx)

    def get_entry(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._load_index_locked()["tasks"].get(task_id)
            return dict(entry) if isinstance(entry, dict) else None

    def list_tasks(self, *, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return self.query_tasks(status=status, limit=limit)["tasks"]

    def query_tasks(
        self,
        *,
        status: str | None = None,
        kind: str | None = None,
        interaction_mode: str | None = None,
        group: str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Server-side filter and paginate registered tasks (newest first).

        ``status="active"`` matches any in-flight status (pending/running/settling).
        ``group="automation"`` maps to autonomous/campaign work, ``group="history"`` to plain runs.
        ``q`` is a case-insensitive substring match over task id, title, objective, workdir, model and reason.
        """
        with self._lock:
            entries = list(self._load_index_locked()["tasks"].values())
        active = {"pending", "running", "settling"}
        needle = (q or "").strip().lower()
        rows: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            sp = Path(entry["state_path"]) if entry.get("state_path") else None
            if sp and sp.is_file():
                try:
                    rec = TaskLifecycleStore(sp).load()
                    merged = dict(entry)
                    merged["title"] = rec.title or merged.get("title", "")
                    merged["objective"] = rec.objective
                    merged["status"] = rec.status
                    merged["status_reason"] = rec.status_reason
                    merged["updated_at"] = rec.updated_at
                    merged["summary"] = rec.summary
                    if rec.interaction_mode:
                        merged["interaction_mode"] = rec.interaction_mode
                    if rec.kind:
                        merged["kind"] = rec.kind
                except Exception:
                    merged = dict(entry)
            else:
                merged = dict(entry)
            st = merged.get("status")
            if status:
                if status == "active":
                    if st not in active:
                        continue
                elif st != status:
                    continue
            if kind and merged.get("kind") != kind:
                continue
            if interaction_mode and merged.get("interaction_mode") != interaction_mode:
                continue
            if group == "automation" and merged.get("kind") != "campaign":
                continue
            if group == "history" and merged.get("kind") == "campaign":
                continue
            if needle:
                hay = " ".join(str(merged.get(k) or "") for k in (
                    "task_id", "title", "objective", "workdir", "model_id", "provider_alias", "status_reason",
                    "profile",
                )).lower()
                if needle not in hay:
                    continue
            rows.append(merged)
        rows.sort(key=lambda r: float(r.get("updated_at") or r.get("created_at") or 0.0), reverse=True)
        total = len(rows)
        off = max(0, int(offset))
        lim = max(1, int(limit))
        page = rows[off: off + lim]
        return {
            "count": len(page),
            "total": total,
            "limit": lim,
            "offset": off,
            "has_more": off + len(page) < total,
            "tasks": page,
        }

    def get_record(self, task_id: str) -> TaskRecord | None:
        entry = self.get_entry(task_id)
        if not entry or not entry.get("state_path"):
            return None
        sp = Path(entry["state_path"])
        if not sp.is_file():
            return None
        return TaskLifecycleStore(sp).load()

    def get_events(
        self,
        task_id: str,
        *,
        after_seq: int = 0,
        event_types: list[str] | tuple[str, ...] | set[str] | None = None,
        limit: int | None = None,
    ) -> list[RillEvent]:
        entry = self.get_entry(task_id)
        if not entry or not entry.get("events_path"):
            return []
        return read_events_jsonl(
            Path(entry["events_path"]),
            after_seq=after_seq,
            event_types=event_types,
            limit=limit,
        )

    def resolve_goal_path(self, task_id: str) -> Path | None:
        entry = self.get_entry(task_id)
        if not entry:
            return None
        if entry.get("goal_path") and Path(entry["goal_path"]).is_file():
            return Path(entry["goal_path"])
        sess = Path(entry["session_dir"])
        for cand in (sess / "rill_meta" / "goal.json", sess / "campaign_meta" / "goal.json"):
            if cand.is_file():
                return cand
        return None

    def resolve_memory_path(self, task_id: str) -> Path | None:
        entry = self.get_entry(task_id)
        if not entry:
            return None
        if entry.get("memory_path") and Path(entry["memory_path"]).is_file():
            return Path(entry["memory_path"])
        sess = Path(entry["session_dir"])
        for cand in (
            sess / "campaign_meta" / "blackboard.json",
            sess / "rill_meta" / "blackboard.json",
            sess / "rill_meta" / "memory.json",
            sess / "campaign_meta" / "memory.json",
        ):
            if cand.is_file():
                return cand
        return None

    def build_dual_graph(self, task_id: str) -> dict[str, Any]:
        """Assemble the unified Exploration Graph + Code Asset Graph DTO for CLI/Workbench."""
        entry = self.get_entry(task_id)
        if not entry:
            raise KeyError(f"Unknown task_id: {task_id!r}")
        sess = Path(entry["session_dir"])
        workdir = Path(entry["workdir"])

        exp_nodes: list[dict[str, Any]] = []
        exp_edges: list[dict[str, Any]] = []
        asset_nodes: list[dict[str, Any]] = []
        asset_edges: list[dict[str, Any]] = []
        anchors: list[dict[str, str]] = []
        seen_assets: set[str] = set()

        def _add_asset(asset_id: str, *, kind: str, label: str, path: str = "") -> None:
            if asset_id in seen_assets:
                return
            seen_assets.add(asset_id)
            asset_nodes.append({"id": asset_id, "kind": kind, "label": label, "path": path})

        # 1. Goal & criteria nodes
        gpath = self.resolve_goal_path(task_id)
        goal_node_id: str | None = None
        if gpath and gpath.is_file():
            gdata = GoalStore(gpath).load()
            goal_node_id = str(gdata.get("goal_id") or "goal")
            exp_nodes.append({
                "id": goal_node_id,
                "kind": "goal",
                "label": f"Goal v{gdata.get('version', 1)}",
                "summary": str(gdata.get("objective") or ""),
                "state": str(gdata.get("status") or "active"),
            })
            for crit in gdata.get("criteria") or []:
                cid = f"crit:{crit.get('id')}"
                exp_nodes.append({
                    "id": cid,
                    "kind": "criterion",
                    "label": str(crit.get("id") or cid),
                    "summary": str(crit.get("description") or ""),
                    "state": str(crit.get("status") or "pending"),
                    "path": crit.get("path"),
                })
                exp_edges.append({"from": cid, "rel": "proves", "to": goal_node_id})
                if crit.get("path"):
                    aid = f"asset:file:{crit['path']}"
                    _add_asset(aid, kind="deliverable", label=str(crit["path"]), path=str(crit["path"]))
                    anchors.append({"exploration_id": cid, "asset_id": aid, "rel": "checks"})

        # 2. Team specialists from team_state.json
        team_state_path = sess / "rill_meta" / "team" / "team_state.json"
        if team_state_path.is_file():
            tdata = _read_json_safe(team_state_path)
            for m in tdata.get("members") or []:
                mid = f"team:{m.get('name')}"
                exp_nodes.append({
                    "id": mid,
                    "kind": "team",
                    "label": str(m.get("name") or ""),
                    "summary": str(m.get("role") or ""),
                    "state": str(m.get("status") or "done"),
                    "turns": m.get("turns"),
                    "cost_usd": m.get("cost_usd"),
                })
                if goal_node_id:
                    exp_edges.append({"from": goal_node_id, "rel": "spawns", "to": mid})

        # 3. ExplorationGraphStore nodes, edges & SHA-256 evidence anchors
        freshness: dict[str, Any] | None = None
        mpath = self.resolve_memory_path(task_id)
        if mpath and mpath.is_file():
            mstore = ExplorationGraphStore(mpath)
            mdata = mstore.load()
            if workdir.is_dir():
                freshness = mstore.check_evidence_freshness(workdir)
            ev_map = mdata.get("evidence") or {}
            for nid, node in (mdata.get("nodes") or {}).items():
                exp_nodes.append({
                    "id": nid,
                    "kind": str(node.get("kind") or "fact"),
                    "label": str(node.get("id") or nid),
                    "summary": str(node.get("summary") or ""),
                    "state": str(node.get("state") or "active"),
                    "scope": str(node.get("scope") or "global"),
                    "stale": bool(node.get("stale", False)),
                })
                for eid in node.get("evidence_ids") or []:
                    ev = ev_map.get(eid)
                    if isinstance(ev, dict) and ev.get("rel_path"):
                        aid = f"asset:file:{ev['rel_path']}"
                        _add_asset(aid, kind="source_file", label=str(ev["rel_path"]), path=str(ev["rel_path"]))
                        anchors.append({"exploration_id": nid, "asset_id": aid, "rel": "evidenced_by"})
            for edge in mdata.get("edges") or []:
                exp_edges.append({
                    "from": str(edge.get("from") or ""),
                    "rel": str(edge.get("rel") or "related"),
                    "to": str(edge.get("to") or ""),
                })

        # 4. Security SurfaceMap / Ledger asset graph (when present)
        for cand in (sess / "rill_meta" / "surface_map.json", sess / "campaign_meta" / "surface_map.json"):
            if cand.is_file():
                smap = _read_json_safe(cand)
                for shard in (smap.get("shards") or [])[:40]:
                    sid = f"asset:shard:{shard.get('id')}"
                    _add_asset(sid, kind="shard", label=str(shard.get("id") or sid), path=str(shard.get("dir") or ""))
                    for fp in (shard.get("files") or [])[:12]:
                        fid = f"asset:file:{fp}"
                        _add_asset(fid, kind="source_file", label=str(fp), path=str(fp))
                        asset_edges.append({"from": sid, "rel": "contains", "to": fid})
                break

        return {
            "task_id": task_id,
            "exploration": {"nodes": exp_nodes, "edges": exp_edges},
            "assets": {"nodes": asset_nodes, "edges": asset_edges},
            "anchors": anchors,
            "freshness": freshness,
            "summary": {
                "exploration_nodes": len(exp_nodes),
                "exploration_edges": len(exp_edges),
                "asset_nodes": len(asset_nodes),
                "asset_edges": len(asset_edges),
                "anchors": len(anchors),
            },
        }
