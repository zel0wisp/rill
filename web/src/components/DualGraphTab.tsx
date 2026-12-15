import { useEffect, useMemo, useRef, useState } from "react";
import {
  FileCode2,
  Maximize2,
  Minus,
  Pause,
  Play,
  Plus,
  RefreshCw,
  ShieldCheck,
  Target,
  Users,
} from "lucide-react";
import type { DualGraphDTO, RillEvent } from "../types";
import { formatClock } from "../utils";

interface DualGraphTabProps {
  graph: DualGraphDTO | null;
  events: RillEvent[];
  onRefreshGraph: () => Promise<void>;
  onPreviewFile: (path: string, root: "workdir" | "session") => Promise<void>;
}

interface PositionedNode {
  id: string;
  band: "exploration" | "asset";
  kind: string;
  label: string;
  summary: string;
  state: string;
  path?: string | null;
  stale?: boolean;
  x: number;
  y: number;
}

const NODE_W = 196;
const NODE_H = 74;

export function DualGraphTab({
  graph,
  events,
  onRefreshGraph,
  onPreviewFile,
}: DualGraphTabProps) {
  const [zoom, setZoom] = useState(1);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [cursorSeq, setCursorSeq] = useState<number>(-1); // -1 = live latest
  const [playing, setPlaying] = useState(false);
  const canvasRef = useRef<HTMLDivElement | null>(null);

  const maxSeq = events.length > 0 ? events[events.length - 1].seq : 0;
  const activeSeq = cursorSeq < 0 ? maxSeq : cursorSeq;

  useEffect(() => {
    if (!playing || maxSeq <= 0) return;
    const timer = window.setInterval(() => {
      setCursorSeq((prev) => {
        const cur = prev < 0 ? 1 : prev + 1;
        if (cur >= maxSeq) {
          setPlaying(false);
          return -1;
        }
        return cur;
      });
    }, 650);
    return () => window.clearInterval(timer);
  }, [playing, maxSeq]);

  const layout = useMemo(() => {
    if (!graph) {
      return { nodes: [] as PositionedNode[], width: 880, height: 380 };
    }
    const exp = graph.exploration.nodes;
    const assets = graph.assets.nodes;

    // Organize Exploration nodes into columns by kind: goal -> criterion/team -> finding/hypothesis/fact
    const col0 = exp.filter((n) => n.kind === "goal");
    const col1 = exp.filter((n) => n.kind === "criterion" || n.kind === "team");
    const col2 = exp.filter((n) => n.kind !== "goal" && n.kind !== "criterion" && n.kind !== "team");
    const expCols = [col0, col1, col2].filter((c) => c.length > 0);

    const positioned: PositionedNode[] = [];
    let maxExpY = 120;
    expCols.forEach((col, ci) => {
      col.forEach((n, ri) => {
        const x = 28 + ci * 246;
        const y = 36 + ri * 98;
        maxExpY = Math.max(maxExpY, y + NODE_H);
        positioned.push({
          id: n.id,
          band: "exploration",
          kind: n.kind,
          label: n.label || n.id,
          summary: n.summary || "",
          state: n.state || "active",
          path: n.path,
          stale: n.stale,
          x,
          y,
        });
      });
    });

    const assetTop = Math.max(210, maxExpY + 56);
    const assetCols = Math.max(3, expCols.length);
    assets.forEach((a, idx) => {
      const ci = idx % assetCols;
      const ri = Math.floor(idx / assetCols);
      positioned.push({
        id: a.id,
        band: "asset",
        kind: a.kind,
        label: a.label || a.path || a.id,
        summary: a.path || "",
        state: a.kind,
        path: a.path,
        x: 28 + ci * 246,
        y: assetTop + ri * 94,
      });
    });

    const maxX = positioned.reduce((m, n) => Math.max(m, n.x + NODE_W + 40), 860);
    const maxY = positioned.reduce((m, n) => Math.max(m, n.y + NODE_H + 40), 380);
    return { nodes: positioned, width: maxX, height: maxY };
  }, [graph]);

  const nodeMap = useMemo(() => {
    const m = new Map<string, PositionedNode>();
    for (const n of layout.nodes) m.set(n.id, n);
    return m;
  }, [layout.nodes]);

  const effectiveSelectedId = selectedId && nodeMap.has(selectedId) ? selectedId : layout.nodes[0]?.id ?? null;
  const selectedNode = effectiveSelectedId ? nodeMap.get(effectiveSelectedId) ?? null : null;

  const allLinks = useMemo(() => {
    if (!graph) return [];
    const list: { from: string; to: string; rel: string; kind: "exp" | "asset" | "anchor" }[] = [];
    for (const e of graph.exploration.edges) {
      if (nodeMap.has(e.from) && nodeMap.has(e.to)) {
        list.push({ from: e.from, to: e.to, rel: e.rel, kind: "exp" });
      }
    }
    for (const e of graph.assets.edges) {
      if (nodeMap.has(e.from) && nodeMap.has(e.to)) {
        list.push({ from: e.from, to: e.to, rel: e.rel, kind: "asset" });
      }
    }
    for (const a of graph.anchors) {
      if (nodeMap.has(a.exploration_id) && nodeMap.has(a.asset_id)) {
        list.push({ from: a.exploration_id, to: a.asset_id, rel: a.rel, kind: "anchor" });
      }
    }
    return list;
  }, [graph, nodeMap]);

  const connectedIds = useMemo(() => {
    const s = new Set<string>();
    if (!effectiveSelectedId) return s;
    s.add(effectiveSelectedId);
    for (const l of allLinks) {
      if (l.from === effectiveSelectedId) s.add(l.to);
      if (l.to === effectiveSelectedId) s.add(l.from);
    }
    return s;
  }, [allLinks, effectiveSelectedId]);

  const eventAtCursor = useMemo(() => {
    if (events.length === 0) return null;
    if (cursorSeq < 0) return events[events.length - 1];
    return events.find((e) => e.seq === cursorSeq) || events[events.length - 1];
  }, [events, cursorSeq]);

  const handlePanStart = (e: React.PointerEvent<HTMLDivElement>) => {
    if ((e.target as HTMLElement).closest("button")) return;
    const el = canvasRef.current;
    if (!el) return;
    const startX = e.clientX;
    const startY = e.clientY;
    const startLeft = el.scrollLeft;
    const startTop = el.scrollTop;
    el.setPointerCapture(e.pointerId);
    const onMove = (ev: PointerEvent) => {
      el.scrollLeft = startLeft + (startX - ev.clientX);
      el.scrollTop = startTop + (startY - ev.clientY);
    };
    const onUp = () => {
      el.removeEventListener("pointermove", onMove);
      el.removeEventListener("pointerup", onUp);
      el.removeEventListener("pointercancel", onUp);
    };
    el.addEventListener("pointermove", onMove);
    el.addEventListener("pointerup", onUp);
    el.addEventListener("pointercancel", onUp);
  };

  const renderNodeIcon = (n: PositionedNode) => {
    if (n.band === "asset") return <FileCode2 size={14} style={{ color: "var(--blue)" }} />;
    if (n.kind === "goal") return <Target size={14} style={{ color: "var(--accent)" }} />;
    if (n.kind === "team") return <Users size={14} style={{ color: "var(--green)" }} />;
    return <ShieldCheck size={14} style={{ color: n.stale ? "var(--amber)" : "var(--green)" }} />;
  };

  return (
    <div className="box graph-box">
      <div className="spread wrap graph-toolbar">
        <div className="row wrap">
          <strong>探索图 × 代码资产双图</strong>
          {graph ? (
            <small>
              探索节点 {graph.summary.exploration_nodes} · 资产节点 {graph.summary.asset_nodes} · 跨图锚点{" "}
              {graph.summary.anchors}
            </small>
          ) : null}
          {graph?.freshness ? (
            <span className="tag" style={{ color: (graph.freshness.stale || 0) > 0 ? "var(--amber)" : "var(--green)" }}>
              SHA-256 Fresh {graph.freshness.fresh ?? 0} / Stale {graph.freshness.stale ?? 0}
            </span>
          ) : null}
        </div>
        <div className="row">
          <button className="btn-icon btn-edge" onClick={() => setZoom((z) => Math.max(0.6, +(z * 0.85).toFixed(2)))}>
            <Minus size={14} />
          </button>
          <small className="mono">{Math.round(zoom * 100)}%</small>
          <button className="btn-icon btn-edge" onClick={() => setZoom((z) => Math.min(2.2, +(z * 1.18).toFixed(2)))}>
            <Plus size={14} />
          </button>
          <button className="btn-edge" style={{ padding: "5px 9px", fontSize: 12 }} onClick={() => setZoom(1)}>
            <Maximize2 size={13} />
            <span>适应</span>
          </button>
          <button className="btn-icon btn-edge" onClick={() => void onRefreshGraph()} title="刷新双图">
            <RefreshCw size={14} />
          </button>
        </div>
      </div>

      <div className="graph-canvas" ref={canvasRef} onPointerDown={handlePanStart}>
        {layout.nodes.length === 0 ? (
          <div style={{ padding: 48, textAlign: "center" }} className="muted">
            当前任务尚未产生 Goal、Team、Memory 或代码资产节点。任务运行后点击右上角刷新即可查看。
          </div>
        ) : (
          <div style={{ width: layout.width * zoom, height: layout.height * zoom, position: "relative" }}>
            <div
              className="graph-plane"
              style={{
                width: layout.width,
                height: layout.height,
                transform: `scale(${zoom})`,
              }}
            >
              <svg
                width={layout.width}
                height={layout.height}
                viewBox={`0 0 ${layout.width} ${layout.height}`}
                style={{ position: "absolute", inset: 0, pointerEvents: "none" }}
              >
                {allLinks.map((lnk, idx) => {
                  const a = nodeMap.get(lnk.from);
                  const b = nodeMap.get(lnk.to);
                  if (!a || !b) return null;
                  const active = connectedIds.has(lnk.from) && connectedIds.has(lnk.to);
                  const x1 = lnk.kind === "anchor" ? a.x + NODE_W / 2 : a.x + NODE_W;
                  const y1 = lnk.kind === "anchor" ? a.y + NODE_H : a.y + NODE_H / 2;
                  const x2 = lnk.kind === "anchor" ? b.x + NODE_W / 2 : b.x;
                  const y2 = lnk.kind === "anchor" ? b.y : b.y + NODE_H / 2;
                  const d =
                    lnk.kind === "anchor"
                      ? `M${x1} ${y1} C${x1} ${(y1 + y2) / 2} ${x2} ${(y1 + y2) / 2} ${x2} ${y2}`
                      : `M${x1} ${y1} C${x1 + 40} ${y1} ${x2 - 40} ${y2} ${x2} ${y2}`;
                  const stroke = active
                    ? lnk.kind === "anchor"
                      ? "var(--blue)"
                      : "var(--accent)"
                    : "rgba(136,138,160,0.45)";
                  return (
                    <path
                      key={`${lnk.from}-${lnk.to}-${idx}`}
                      d={d}
                      fill="none"
                      stroke={stroke}
                      strokeWidth={active ? 2.2 : 1.5}
                      className={active && lnk.kind === "anchor" ? "graph-edge-flow" : ""}
                    />
                  );
                })}
              </svg>

              {layout.nodes.map((n) => (
                <button
                  key={n.id}
                  className={`graph-node ${n.band === "asset" ? "asset-node" : ""} ${
                    effectiveSelectedId === n.id ? "selected" : ""
                  }`}
                  style={{ left: n.x, top: n.y }}
                  onClick={() => setSelectedId(n.id)}
                >
                  <div className="spread" style={{ gap: 6 }}>
                    <span className="row" style={{ gap: 5, fontSize: 11, color: "var(--muted)" }}>
                      {renderNodeIcon(n)}
                      <span>{n.kind}</span>
                    </span>
                    <small style={{ fontSize: 11 }}>{n.stale ? "stale" : n.state}</small>
                  </div>
                  <strong title={n.label}>{n.label}</strong>
                </button>
              ))}
            </div>
          </div>
        )}
      </div>

      <div className="graph-timeline">
        <button
          className="btn-edge"
          style={{ padding: "5px 10px", fontSize: 12 }}
          disabled={maxSeq <= 1}
          onClick={() => {
            if (!playing && (cursorSeq < 0 || cursorSeq >= maxSeq)) {
              setCursorSeq(1);
            }
            setPlaying((p) => !p);
          }}
        >
          {playing ? <Pause size={13} /> : <Play size={13} />}
          <span>{playing ? "暂停回放" : "事件回放"}</span>
        </button>
        <span className="mono" style={{ fontSize: 12 }}>
          seq #{activeSeq} / {maxSeq}
        </span>
        <input
          type="range"
          min={maxSeq > 0 ? 1 : 0}
          max={Math.max(1, maxSeq)}
          value={Math.max(0, activeSeq)}
          disabled={maxSeq === 0}
          onChange={(e) => {
            setPlaying(false);
            const v = Number(e.target.value);
            setCursorSeq(v >= maxSeq ? -1 : v);
          }}
        />
        <button
          className="btn-edge"
          style={{
            padding: "5px 10px",
            fontSize: 12,
            color: cursorSeq < 0 ? "var(--green)" : "var(--accent)",
          }}
          onClick={() => {
            setPlaying(false);
            setCursorSeq(-1);
          }}
        >
          {cursorSeq < 0 ? "● 最新" : "回到最新"}
        </button>
      </div>

      {eventAtCursor ? (
        <div
          className="row wrap"
          style={{
            padding: "8px 16px",
            borderTop: "1px solid var(--border)",
            background: "var(--card-2)",
            fontSize: 12,
          }}
        >
          <span className="mono muted">#{eventAtCursor.seq}</span>
          <span className="mono muted">{formatClock(eventAtCursor.ts)}</span>
          <span className="tag mono">{eventAtCursor.type}</span>
          <span className="muted">{JSON.stringify(eventAtCursor.payload)}</span>
        </div>
      ) : null}

      <div className="graph-inspect">
        {selectedNode ? (
          <div>
            <div className="spread wrap" style={{ marginBottom: 6 }}>
              <div className="row">
                {renderNodeIcon(selectedNode)}
                <h3>{selectedNode.label}</h3>
                <span className="tag">{selectedNode.band === "asset" ? "代码资产" : "探索节点"}</span>
                <span className="tag">{selectedNode.kind}</span>
              </div>
              <small className="mono">{selectedNode.id}</small>
            </div>
            <p className="muted" style={{ marginBottom: 10 }}>
              {selectedNode.summary || "无附加摘要"}
            </p>
            <div className="row wrap">
              {selectedNode.path ? (
                <button
                  className="btn-edge"
                  onClick={() => void onPreviewFile(selectedNode.path!, "workdir")}
                >
                  <FileCode2 size={14} />
                  <span>预览文件：{selectedNode.path}</span>
                </button>
              ) : null}
            </div>
          </div>
        ) : (
          <small>点击画布中的任意探索节点或代码资产节点查看详情与证据锚点。</small>
        )}
      </div>
    </div>
  );
}
