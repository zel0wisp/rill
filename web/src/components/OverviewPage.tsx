import { useState } from "react";
import { ChevronRight, Layers, Plus } from "lucide-react";
import type { DoctorResponse, TaskListItem } from "../types";
import { formatCost, formatDuration, isActiveStatus, statusLabel } from "../utils";

interface OverviewPageProps {
  tasks: TaskListItem[];
  doctor: DoctorResponse | null;
  onSelectTask: (taskId: string) => void;
  onCreateTask: () => void;
}

const FILTER_OPTIONS = [
  { id: "all", label: "全部" },
  { id: "active", label: "运行中" },
  { id: "waiting_approval", label: "待审批" },
  { id: "completed", label: "已完成" },
  { id: "stopped", label: "已停止" },
  { id: "failed", label: "失败" },
];

export function OverviewPage({
  tasks,
  doctor,
  onSelectTask,
  onCreateTask,
}: OverviewPageProps) {
  const [filter, setFilter] = useState("all");

  const activeCount = tasks.filter((t) => isActiveStatus(t.status)).length;
  const approvalCount = tasks.filter((t) => t.status === "waiting_approval").length;
  const totalCost = tasks.reduce((acc, t) => acc + (Number(t.summary?.cost_usd) || 0), 0);

  const visible = tasks.filter((t) => {
    if (filter === "all") return true;
    if (filter === "active") return isActiveStatus(t.status);
    return t.status === filter;
  });

  return (
    <div>
      <div className="spread wrap">
        <div>
          <h1>工作台概览</h1>
          <small>统一观测所有 `rill run` 与 `rill campaign` 任务状态、实时事件流与成本预算</small>
        </div>
        <button className="btn-primary" onClick={onCreateTask}>
          <Plus size={15} />
          <span>新建任务</span>
        </button>
      </div>

      <div className="tiles">
        <div className="box">
          <small>任务总数</small>
          <div className="metric-big">{tasks.length}</div>
        </div>
        <div className="box">
          <small>运行中 / 待审批</small>
          <div className="metric-big">
            {activeCount} <span style={{ fontSize: 16, color: "var(--amber)" }}>/ {approvalCount}</span>
          </div>
        </div>
        <div className="box">
          <small>累计已知成本</small>
          <div className="metric-big">{formatCost(totalCost, true)}</div>
        </div>
        <div className="box">
          <small>环境诊断（Doctor）</small>
          <div
            className="metric-big"
            style={{ color: doctor?.ok ? "var(--green)" : "var(--amber)", fontSize: 22 }}
          >
            {doctor ? (doctor.ok ? "健康就绪" : "需要检查") : "加载中…"}
          </div>
        </div>
      </div>

      <div className="spread wrap" style={{ marginBottom: 8 }}>
        <h2>全部任务</h2>
        <div className="row wrap">
          {FILTER_OPTIONS.map((opt) => (
            <button
              key={opt.id}
              className={filter === opt.id ? "btn-primary" : "btn-edge"}
              style={{ padding: "5px 11px", fontSize: 12 }}
              onClick={() => setFilter(opt.id)}
            >
              {opt.label}
            </button>
          ))}
        </div>
      </div>

      {visible.length === 0 ? (
        <div className="box" style={{ textAlign: "center", padding: 36 }}>
          <p className="muted" style={{ marginBottom: 14 }}>
            当前筛选条件下暂无任务。可以通过右上角“新建任务”或在终端运行 `rill run` 创建任务。
          </p>
          <button className="btn-primary" onClick={onCreateTask}>
            <Plus size={15} />
            <span>创建第一个任务</span>
          </button>
        </div>
      ) : (
        visible.map((t) => (
          <button key={t.task_id} className="task-row" onClick={() => onSelectTask(t.task_id)}>
            <div className="row grow" style={{ minWidth: 0 }}>
              <Layers size={16} style={{ color: "var(--accent)", flex: "none" }} />
              <div className="grow" style={{ minWidth: 0 }}>
                <div style={{ fontWeight: 600 }}>{t.title || t.task_id}</div>
                <small
                  style={{
                    display: "block",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    whiteSpace: "nowrap",
                  }}
                >
                  {t.objective || t.workdir}
                </small>
              </div>
            </div>
            <div className="row wrap">
              <span className="tag">{t.profile}</span>
              <span className="tag mono">{t.provider_alias || "default"}</span>
              <span className={`tag status-${t.status}`}>
                <span className="dot" />
                {statusLabel(t.status)}
              </span>
              <small className="mono">{formatDuration(t.summary?.elapsed_s)}</small>
              <small className="mono">{formatCost(t.summary?.cost_usd, t.summary?.cost_known ?? true)}</small>
              <ChevronRight size={15} />
            </div>
          </button>
        ))
      )}
    </div>
  );
}
