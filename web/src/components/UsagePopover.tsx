import { useEffect, useRef, useState } from "react";
import { Gauge, X } from "lucide-react";
import type { TaskRecord } from "../types";
import { formatCost, formatDuration } from "../utils";

// Keep an anchored menu below the sticky header even on short screens.
export function revealPopover(node: HTMLDivElement | null) {
  node?.scrollIntoView({ block: "nearest", inline: "nearest" });
}

export function UsagePopover({ task }: { task: TaskRecord }) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const { cost_usd: cost, cost_known, elapsed_s, turns } = task.summary ?? {};
  const limit = task.max_cost_usd;
  const known = cost != null && cost_known !== false;
  const percent = known && limit != null && limit > 0 ? Math.max(0, cost / limit * 100) : null;

  useEffect(() => {
    if (!open) return;
    const outside = (e: PointerEvent) => {
      if (!root.current?.contains(e.target as Node)) setOpen(false);
    };
    const escape = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setOpen(false);
        toggle.current?.focus();
      }
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);

  return (
    <div ref={root} className="usage-control" onBlur={e => {
      if (e.relatedTarget !== null && !e.currentTarget.contains(e.relatedTarget)) setOpen(false);
    }}>
      <button ref={toggle} className="composer-tool" type="button" title="任务用量" aria-label="任务用量"
        aria-expanded={open} onClick={() => setOpen(!open)}>
        {percent == null ? <Gauge size={18}/> : (
          <svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
            <circle cx="10" cy="10" r="8" opacity=".24"/>
            <circle cx="10" cy="10" r="8" pathLength="100" strokeDasharray={Math.min(100, percent) + " 100"} transform="rotate(-90 10 10)"/>
          </svg>
        )}
      </button>
      {open && <div ref={revealPopover} className="usage-pop" role="region" aria-label="本次任务用量">
        <div className="spread">
          <strong>本次任务用量</strong>
          <button className="btn-icon" aria-label="关闭用量" onClick={() => { setOpen(false); toggle.current?.focus(); }}><X size={14}/></button>
        </div>
        <div className="spread"><span>费用</span><b>{known ? formatCost(cost) : "暂无数据"}</b></div>
        {percent != null && <progress aria-label="预算占比" max={100} value={Math.min(percent, 100)} />}
        <div className="spread"><span>预算上限</span><span>{limit == null ? "未设置" : formatCost(limit)}{percent != null && " · 已用 " + Math.round(percent) + "%"}</span></div>
        <hr/>
        <div className="spread"><span>当前模型</span><b>{task.model_id || task.provider_alias || "默认"}</b></div>
        <div className="spread"><span>运行轮次</span><b>{turns ?? "—"}</b></div>
        <div className="spread"><span>累计耗时</span><b>{formatDuration(elapsed_s)}</b></div>
      </div>}
    </div>
  );
}
