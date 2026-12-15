"""Revisable exploration memory CLI (`rill memory` / `python -m rill.memory`).

Exposes query / list / show / record / supersede / evidence / freshness / export-graph
over `$RILL_MEMORY_FILE` (or `--file`), keeping exploration graph and revisable lessons
inspectable by agents, humans, and the future Workbench UI.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from rill.core.graph_memory import ExplorationGraphStore

SCOPE_GUIDANCE = (
    "Check each entry's scope and assumptions against live workspace evidence. "
    "Current workspace data takes precedence over historical memory; update stale entries "
    "via `rill memory supersede`."
)


def _resolve_store(file_arg: str | None) -> ExplorationGraphStore:
    raw = file_arg or os.environ.get("RILL_MEMORY_FILE")
    if not raw:
        raise SystemExit("Memory file not specified: set $RILL_MEMORY_FILE or pass --file PATH")
    return ExplorationGraphStore(Path(raw))


def register_memory_subparsers(sub: argparse._SubParsersAction) -> None:
    p_q = sub.add_parser("query", help="Query active (or all) memory lessons/facts/findings")
    p_q.add_argument("--scope", default=None, help="Exact scope filter (e.g., vendor:Acme)")
    p_q.add_argument("--q", default="", help="Substring search query")
    p_q.add_argument("--include-superseded", action="store_true")

    p_l = sub.add_parser("list", help="List memory entries with optional status/kind filter")
    p_l.add_argument("--scope", default=None)
    p_l.add_argument("--kind", default=None)
    p_l.add_argument("--include-superseded", action="store_true")

    p_sh = sub.add_parser("show", help="Inspect a single node by ID")
    p_sh.add_argument("node_id")

    p_r = sub.add_parser("record", help="Record a new fact, lesson, finding, or tool_artifact")
    p_r.add_argument("--kind", default="lesson", choices=["lesson", "fact", "finding", "refuted", "tool_artifact"])
    p_r.add_argument("--summary", required=True)
    p_r.add_argument("--scope", default="global")
    p_r.add_argument("--assumption", action="append", default=[])
    p_r.add_argument("--source", default="agent")

    p_s = sub.add_parser("supersede", help="Mark an outdated entry superseded with counter-example and replacement")
    p_s.add_argument("--old-id", required=True)
    p_s.add_argument("--summary", required=True)
    p_s.add_argument("--counter-example", required=True)
    p_s.add_argument("--assumption", action="append", default=[])
    p_s.add_argument("--source", default="agent")

    p_e = sub.add_parser("evidence", help="Record SHA-256 content-hashed evidence snapshot")
    p_e.add_argument("--kind", default="file_excerpt")
    p_e.add_argument("--summary", required=True)
    p_e.add_argument("--rel-path", default=None)
    p_e.add_argument("--line-range", default=None)
    p_e.add_argument("--workspace", default=".")

    p_f = sub.add_parser("freshness", help="Check SHA-256 freshness of stored evidence against workspace")
    p_f.add_argument("--workspace", default=".")

    p_g = sub.add_parser("export-graph", help="Export full exploration graph + Hot/Cold folding summary as JSON")
    p_g.add_argument("--min-block-size", type=int, default=2)
    p_g.add_argument("--workspace", default=None, help="Optional workspace path to attach live evidence freshness")


def dispatch_memory(args: argparse.Namespace) -> int:
    store = _resolve_store(args.file)
    cmd = args.mem_cmd

    if cmd == "query":
        items = store.query_memory(
            query=args.q,
            scope=args.scope,
            include_superseded=args.include_superseded,
        )
        print(json.dumps({"count": len(items), "items": items, "scope_guidance": SCOPE_GUIDANCE}, indent=2, ensure_ascii=False))
        return 0

    if cmd == "list":
        items = store.query_memory(scope=args.scope, include_superseded=args.include_superseded)
        if args.kind:
            items = [x for x in items if x.get("kind") == args.kind]
        print(json.dumps({"count": len(items), "items": items}, indent=2, ensure_ascii=False))
        return 0

    if cmd == "show":
        data = store.load()
        node = (data.get("nodes") or {}).get(args.node_id)
        if node is None:
            print(json.dumps({"ok": False, "error": f"node {args.node_id!r} not found"}, ensure_ascii=False))
            return 1
        edges = [e for e in (data.get("edges") or []) if e.get("from") == args.node_id or e.get("to") == args.node_id]
        print(json.dumps({"ok": True, "node": node, "edges": edges}, indent=2, ensure_ascii=False))
        return 0

    if cmd == "record":
        node = store.add_node(
            kind=args.kind,
            summary=args.summary,
            scope=args.scope,
            assumptions=args.assumption,
            source=args.source,
        )
        print(json.dumps(node, indent=2, ensure_ascii=False))
        return 0

    if cmd == "supersede":
        node = store.supersede_node(
            old_id=args.old_id,
            new_summary=args.summary,
            counter_example=args.counter_example,
            assumptions=args.assumption,
            source=args.source,
        )
        print(json.dumps(node, indent=2, ensure_ascii=False))
        return 0

    if cmd == "evidence":
        ev = store.record_evidence(
            kind=args.kind,
            summary=args.summary,
            rel_path=args.rel_path,
            line_range=args.line_range,
            workspace=Path(args.workspace),
        )
        print(json.dumps(ev, indent=2, ensure_ascii=False))
        return 0

    if cmd == "freshness":
        res = store.check_evidence_freshness(Path(args.workspace))
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if cmd == "export-graph":
        data = store.load()
        folded = store.fold_cold_nodes(min_block_size=args.min_block_size)
        out = {
            "summary": store.summary(),
            "nodes": list((data.get("nodes") or {}).values()),
            "edges": data.get("edges") or [],
            "evidence": list((data.get("evidence") or {}).values()),
            "cold_digest": folded,
        }
        if args.workspace:
            out["freshness"] = store.check_evidence_freshness(Path(args.workspace))
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m rill.memory", description="Query and update revisable exploration memory")
    parser.add_argument("--file", default=None, help="Path to memory JSON file (default: $RILL_MEMORY_FILE)")
    sub = parser.add_subparsers(dest="mem_cmd", required=True)
    register_memory_subparsers(sub)
    args = parser.parse_args(argv)
    return dispatch_memory(args)


if __name__ == "__main__":
    sys.exit(main())
