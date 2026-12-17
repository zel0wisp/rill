import type { TaskStatus } from "./types";

export const STATUS_LABELS: Record<TaskStatus, string> = {
  idle: "等待消息",
  pending: "待启动",
  running: "运行中",
  settling: "收尾中",
  waiting_approval: "待审批",
  paused: "已暂停",
  completed: "已完成",
  blocked: "已阻塞",
  failed: "失败",
  stopped: "已停止",
};

export function statusLabel(status: string): string {
  return STATUS_LABELS[status as TaskStatus] || status;
}

export function isActiveStatus(status: string): boolean {
  return status === "running" || status === "settling" || status === "pending";
}

export function formatClock(ts?: number | null): string {
  if (!ts) return "--:--:--";
  const d = new Date(ts * 1000);
  return d.toTimeString().slice(0, 8);
}

export function formatDateTime(ts?: number | null): string {
  if (!ts) return "-";
  const d = new Date(ts * 1000);
  return d.toLocaleString();
}

export function formatDuration(seconds?: number | null): string {
  if (seconds === null || seconds === undefined || Number.isNaN(seconds)) return "--";
  const s = Math.max(0, Math.round(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`;
  return `${String(m).padStart(2, "0")}:${String(rem).padStart(2, "0")}`;
}

export function formatCost(cost?: number | null, known = true): string {
  if (!known) return "未知价格";
  if (cost === null || cost === undefined) return "$0.0000";
  if (cost === 0) return "$0.00";
  return `$${cost < 0.01 ? cost.toFixed(4) : cost.toFixed(3)}`;
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function downloadText(filename: string, content: string, mime = "text/plain;charset=utf-8"): void {
  const blob = new Blob([content], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 2000);
}
