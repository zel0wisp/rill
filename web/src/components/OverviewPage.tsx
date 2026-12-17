import { useState } from "react";
import { ChevronRight, Layers, Plus } from "lucide-react";
import type { TaskListItem } from "../types";
import { formatCost, formatDuration, isActiveStatus, statusLabel } from "../utils";

interface OverviewPageProps {
  automation?: boolean;
  tasks: TaskListItem[];
  onSelectTask: (taskId: string) => void;
  onCreateTask: () => void;
}

const FILTER_OPTIONS = [
  { id: "all", label: "全部" },
  { id: "active", label: "运行中" },
  { id: "waiting_approval", label: "待审批" },
  { id: "blocked", label: "受阻" },
  { id: "paused", label: "已暂停" },
  { id: "completed", label: "已完成" },
  { id: "stopped", label: "已停止" },
  { id: "failed", label: "失败" },
];

export function OverviewPage({
  tasks, automation,
  onSelectTask,
  onCreateTask,
}: OverviewPageProps) {
  const [filter, setFilter] = useState("all");

  const visible = tasks.filter((t) => {
    if (filter === "all") return true;
    if (filter === "active") return isActiveStatus(t.status);
    return t.status === filter;
  });

  return (
    <div>
      <div className="spread wrap" style={{ marginBottom: 8 }}>
        <div className="row wrap"><h2>{automation ? "任务中心" : "历史会话"}</h2>
          {automation && <button className="btn-primary" onClick={onCreateTask}><Plus size={15} />新建任务</button>}
        </div>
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
            {automation ? "暂无匹配的任务。设定目标和预算后，Rill 会持续推进并等待验收。" : "当前筛选条件下暂无会话。"}
          </p>
          <button className="btn-primary" onClick={onCreateTask}>
            <Plus size={15} />
            <span>{automation ? "创建自动化任务" : "创建新聊天"}</span>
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
