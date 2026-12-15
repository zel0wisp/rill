import { useMemo, useState } from "react";
import { ChevronRight, FileText, Layers, Terminal } from "lucide-react";
import type { RillEvent, TaskRecord } from "../types";
import { formatClock, formatDuration, statusLabel } from "../utils";

const titles: Record<string, string> = {
  "task.status_changed": "任务状态更新", "task.stop_requested": "已请求停止",
  "task.completed": "任务已完成", "task.failed": "任务失败", "task.stopped": "任务已停止",
  "turn.started": "开始新一轮", "turn.finished": "本轮结束",
  "tool.called": "调用工具", "tool.finished": "工具执行结束", "team.spawned": "团队成员已加入",
  "wave.started": "阶段开始", "wave.finished": "阶段结束", "team.steered": "已发送团队消息",
  "goal.proposal_submitted": "已提交目标修订", "goal.proposal_decided": "目标修订已处理",
  "goal.revised": "目标已更新", "goal.criterion_proved": "验收通过", "goal.criterion_failed": "验收未通过",
  "goal.blocked": "目标受阻", "verifier.checked": "已完成核对", "stuck.detected": "进度停滞",
  "settlement.started": "开始收尾", "settlement.finished": "收尾完成",
};

function text(value: unknown) {
  return typeof value === "string" || typeof value === "number" ? String(value) : "";
}

function failed(ev: RillEvent) {
  return ev.type === "tool.finished" && (ev.payload?.killed === true ||
    (typeof ev.payload?.exit_code === "number" && ev.payload.exit_code !== 0));
}

function toolInfo(ev: RillEvent) {
  const payload = ev.payload ?? {};
  let args = payload.args;
  if (typeof args === "string") {
    try { args = JSON.parse(args); } catch { args = null; }
  }
  const nested = args && typeof args === "object" && !Array.isArray(args)
    ? args as Record<string, unknown> : {};
  const field = (key: string) => text(payload[key]) || text(nested[key]);
  return { detail: field("description") || field("action"), path: field("path") };
}

function readPath(ev: RillEvent) {
  return ev.type === "tool.called" && ev.payload?.tool === "read" ? toolInfo(ev).path : "";
}

export function describeEvent(ev: RillEvent) {
  const p = ev.payload ?? {};
  if (ev.type === "task.status_changed" && text(p.to)) return "任务状态更新为" + statusLabel(text(p.to));
  if (ev.type === "turn.started" && text(p.turn)) return "开始第 " + text(p.turn) + " 轮";
  if (failed(ev)) return p.killed ? "工具执行已中断" : "工具返回非零退出码 " + text(p.exit_code);
  if (readPath(ev)) return "读取 " + readPath(ev);
  if (ev.type === "tool.called") {
    const { detail, path } = toolInfo(ev);
    if (detail || path) return detail || [text(p.tool), path].filter(Boolean).join(" · ");
  }
  const detail = text(p.description) || text(p.name) || text(p.tool);
  if (ev.type === "goal.criterion_proved" && detail) {
    return detail.replace(/^完成(?=.+)/, "").replace(/[。.]$/, "") + "已通过验收。";
  }
  return (titles[ev.type] || ev.type) + (detail ? " · " + detail : "");
}

export const isProgressEvent = (ev: RillEvent) => Object.hasOwn(titles, ev.type);

type Part = { kind: "work" | "update" | "attention"; events: RillEvent[] };
const updates = new Set(["goal.criterion_proved", "goal.revised", "goal.proposal_submitted", "goal.proposal_decided"]);
const warnings = new Set(["goal.blocked", "goal.criterion_failed", "stuck.detected", "task.stop_requested"]);

// Group mechanical events between user-visible milestones, keeping the original order inside each group.
function groupEvents(events: RillEvent[]) {
  const parts: Part[] = [];
  for (const ev of events) {
    if (!isProgressEvent(ev)) continue;
    const kind = failed(ev) || warnings.has(ev.type) ? "attention" : updates.has(ev.type) ? "update" : "work";
    const last = parts.at(-1);
    if (kind === "work" && last?.kind === "work") last.events.push(ev);
    else parts.push({ kind, events: [ev] });
  }
  return parts;
}

function workLabel(events: RillEvent[]) {
  const calls = events.filter(e => e.type === "tool.called");
  const reads = calls.map(readPath).filter(Boolean);
  const other = calls.length - reads.length;
  const joins = events.filter(e => e.type === "team.spawned");
  const labels: string[] = [];
  if (reads.length === 1) labels.push("读取 " + reads[0]);
  if (reads.length > 1) labels.push("读取 " + new Set(reads).size + " 个文件");
  if (calls.length === 1 && other) labels.push(describeEvent(calls[0]));
  else if (other) labels.push("调用工具 " + other + " 次");
  if (joins.length === 1 && text(joins[0].payload?.name)) labels.push(text(joins[0].payload.name) + " 已加入协作");
  else if (joins.length) labels.push(joins.length + " 名成员已加入协作");
  return labels.join("  ·  ") || describeEvent(events[events.length - 1]);
}

function EventDetail({ event }: { event: RillEvent }) {
  const [open, setOpen] = useState(false);
  return (
    <details className="work-detail" onToggle={e => setOpen(e.currentTarget.open)}>
      <summary>
        <time>{formatClock(event.ts)}</time>
        <span>{describeEvent(event)}</span>
        <ChevronRight size={13} />
      </summary>
      {open && <pre>#{event.seq} · {event.type}{"\n"}{JSON.stringify(event.payload, null, 2)}</pre>}
    </details>
  );
}

function WorkPart({ part }: { part: Part }) {
  const [open, setOpen] = useState(false);
  const { events, kind } = part;
  const first = events[0];
  const Icon = events.some(readPath) ? FileText : events.some(e => e.type === "tool.called") ? Terminal : Layers;
  return (
    <details className={"work-part " + kind} onToggle={e => setOpen(e.currentTarget.open)}>
      <summary>
        {kind === "work" && <Icon size={16} />}
        <span>{kind === "work" ? workLabel(events) : describeEvent(first)}</span>
        <ChevronRight className="caret" size={15} />
      </summary>
      {open && <div className="work-log">
        {events.length === 1 ? <pre>{formatClock(first.ts)} · {first.type}{"\n"}{JSON.stringify(first.payload, null, 2)}</pre>
          : events.map(event => <EventDetail key={event.seq} event={event} />)}
      </div>}
    </details>
  );
}

function currentLabel(event?: RillEvent) {
  if (!event) return "等待任务更新";
  if (readPath(event)) return "正在读取 " + readPath(event);
  if (event.type === "tool.called") {
    const { detail, path } = toolInfo(event);
    if (detail || path) return describeEvent(event);
    const tool = text(event.payload?.tool);
    return tool === "bash" ? "正在运行命令" : "正在调用 " + (tool || "工具");
  }
  if (event.type === "settlement.started") return "正在整理结果";
  return "正在处理";
}

export function WorkProgress({ events, task }: { events: RillEvent[]; task: TaskRecord }) {
  const [showEarlier, setShowEarlier] = useState(false);
  const [currentOpen, setCurrentOpen] = useState(false);
  const last = events.at(-1);
  const active = task.status === "running" || task.status === "settling";
  const live = task.status === "running" && !task.summary?.cancel_requested && last?.type === "tool.called";
  const { parts, context } = useMemo(() => {
    const parts = groupEvents(live ? events.slice(0, -1) : events);
    const tail = parts.at(-1);
    // Keep turn boundaries with the active step, not as a separate line of chat.
    const context = tail?.kind === "work" && tail.events.every(e =>
      ["turn.started", "turn.finished", "task.status_changed", "task.completed", "task.stopped", "task.failed"].includes(e.type)
    ) ? parts.pop()!.events : [];
    return { parts, context };
  }, [events, live]);
  const hidden = Math.max(0, parts.length - 7);
  const duration = task.summary?.elapsed_s;
  const stopped = ["completed", "failed", "stopped"].includes(task.status);
  const label = task.summary?.cancel_requested && active ? "正在等待停止确认"
    : task.status === "settling" ? "正在整理结果"
    : active ? currentLabel(last) : statusLabel(task.status);
  const state = (
    <span className={"work-state " + task.status} role="status">
      {active && <i aria-hidden="true" />}
      <span>{live && readPath(last) ? <>正在读取 <code>{readPath(last)}</code></> : label}</span>
      {stopped && duration != null && <span>用时 {formatDuration(duration)}</span>}
    </span>
  );
  return (
    <div className="work-progress">
      {hidden > 0 && <button className="older-work" onClick={() => setShowEarlier(!showEarlier)}>
        {showEarlier ? "收起较早的进度" : "查看更早的 " + hidden + " 条进度"}
      </button>}
      {parts.slice(showEarlier ? 0 : hidden).map(part =>
        <WorkPart key={part.events[0].seq} part={part} />
      )}
      {live || context.length > 0 || (active && currentOpen && last) ? (
        <details className="work-part current" key="current" onToggle={e => setCurrentOpen(e.currentTarget.open)}>
          <summary>
            {state}
            <ChevronRight className="caret" size={15} />
          </summary>
          <div className="work-log">
            {context.map(event => <EventDetail key={event.seq} event={event} />)}
            {!context.length && !live && last && <EventDetail event={last} />}
            {live && <EventDetail event={last} />}
          </div>
        </details>
      ) : state}
    </div>
  );
}
