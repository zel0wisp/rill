import {
  Activity,
  BarChart3,
  Layers,
  LayoutDashboard,
  ListChecks,
  Lock,
  Plus,
  Settings,
  X,
} from "lucide-react";
import type { HealthResponse, PageId, TaskListItem } from "../types";

interface SidebarProps {
  page: PageId;
  selectedTaskId: string | null;
  tasks: TaskListItem[];
  health: HealthResponse | null;
  mobileOpen: boolean;
  onCloseMobile: () => void;
  onNavigate: (page: PageId, taskId?: string | null) => void;
  onCreateTask: () => void;
  onOpenAuth: () => void;
}

const NAV_ITEMS: { id: PageId; label: string; icon: typeof LayoutDashboard }[] = [
  { id: "overview", label: "工作台", icon: LayoutDashboard },
  { id: "tasks", label: "任务管理", icon: ListChecks },
  { id: "usage", label: "用量与诊断", icon: BarChart3 },
  { id: "settings", label: "设置与模型", icon: Settings },
];

export function Sidebar({
  page,
  selectedTaskId,
  tasks,
  health,
  mobileOpen,
  onCloseMobile,
  onNavigate,
  onCreateTask,
  onOpenAuth,
}: SidebarProps) {
  return (
    <aside className={`sidebar ${mobileOpen ? "open" : ""}`}>
      <div className="logo">
        <svg viewBox="0 0 44 44" width={36} height={36} aria-hidden="true">
          <path fill="#c9bbff" d="M4 6H29L40 17H16V30L4 40Z" />
          <path fill="#8e6eea" d="M4 6L16 17H40L28 29L16 18V17Z" />
          <path fill="#76e9ac" d="M16 30L25 21L40 40H26Z" />
        </svg>
        <div className="grow">
          <div className="logo-title">Rill</div>
          <div className="logo-sub">Workbench {health?.version ? `v${health.version}` : ""}</div>
        </div>
        <button className="btn-icon mobile-only" aria-label="关闭侧栏" onClick={onCloseMobile}>
          <X size={16} />
        </button>
      </div>

      {NAV_ITEMS.map(({ id, label, icon: Icon }) => (
        <button
          key={id}
          className={`nav-btn ${page === id ? "active" : ""}`}
          onClick={() => {
            onNavigate(id, id === "tasks" ? selectedTaskId : null);
            onCloseMobile();
          }}
        >
          <Icon size={17} />
          <span>{label}</span>
        </button>
      ))}

      <hr />

      <div className="spread" style={{ padding: "0 8px 6px" }}>
        <small>最近任务</small>
        <button className="btn-icon" title="新建任务" aria-label="新建任务" onClick={onCreateTask}>
          <Plus size={14} />
        </button>
      </div>

      {tasks.length === 0 ? (
        <small style={{ padding: "6px 10px" }}>暂无任务记录</small>
      ) : (
        tasks.slice(0, 7).map((t) => (
          <button
            key={t.task_id}
            className={`nav-btn ${page === "tasks" && selectedTaskId === t.task_id ? "active" : ""}`}
            onClick={() => {
              onNavigate("tasks", t.task_id);
              onCloseMobile();
            }}
            title={t.objective || t.title}
          >
            <Layers size={15} />
            <span
              className="grow"
              style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
            >
              {t.title || t.task_id}
            </span>
            <span className={`dot status-${t.status}`} />
          </button>
        ))
      )}

      <div style={{ marginTop: "auto" }}>
        <hr />
        <button
          className="nav-btn"
          onClick={health?.auth_required ? onOpenAuth : () => onNavigate("usage")}
        >
          {health?.auth_required ? <Lock size={15} /> : <Activity size={15} />}
          <span className="grow">
            {health?.ok ? "本地后端已连接" : "连接后端中…"}
          </span>
          <span
            className="dot"
            style={{ color: health?.ok ? "var(--green)" : "var(--amber)" }}
          />
        </button>
      </div>
    </aside>
  );
}
