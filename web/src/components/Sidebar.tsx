import { Zap, ListChecks, BarChart3, ChevronRight, History, MessageSquare, Puzzle, Search, Settings, SquarePen, X, CalendarClock } from "lucide-react";
import type { HealthResponse, PageId, TaskListItem } from "../types";
import { statusLabel } from "../utils";

interface SidebarProps {
  page: PageId;
  selectedTaskId: string | null;
  tasks: TaskListItem[];
  health: HealthResponse | null;
  mobileOpen: boolean;
  onCloseMobile: () => void;
  onNavigate: (page: PageId, taskId?: string) => void;
  onAutomation: () => void;
  onSearch: () => void;
  onSettings: (section: "general" | "extensions") => void;
}

export function RillMark() {
  return (
    <svg viewBox="0 0 44 44" width="30" height="30" fill="currentColor" aria-hidden="true">
      <path d="M4 6H29L40 17H16V30L4 40Z" />
      <path opacity=".64" d="M4 6L16 17H40L28 29L16 18V17Z" />
      <path opacity=".85" d="M16 30L25 21L40 40H26Z" />
    </svg>
  );
}

export function Sidebar({ page, selectedTaskId, tasks, health, mobileOpen,
  onCloseMobile, onNavigate, onAutomation, onSearch, onSettings }: SidebarProps) {
  const nav = (active: boolean) => active ? "nav-btn active" : "nav-btn";
  return (
    <>
      {mobileOpen && <div className="nav-scrim" onClick={onCloseMobile} />}
      <aside className={"sidebar" + (mobileOpen ? " open" : "")}
        onClick={e => { if ((e.target as Element).closest("button")) onCloseMobile(); }}>
        <div className="logo">
          <RillMark />
          <span className="logo-title grow">Rill</span>
          <button className="btn-icon" title="搜索会话 (Ctrl+K)" aria-label="搜索会话" onClick={onSearch}>
            <Search size={18} />
          </button>
          <button className="btn-icon mobile-only" aria-label="关闭侧栏" onClick={onCloseMobile}><X size={16} /></button>
        </div>
        <button className={nav(page === "new")} onClick={() => onNavigate("new")}>
          <SquarePen size={17} />创建新聊天
        </button>
        <button className="nav-btn" onClick={onAutomation}>
          <Zap size={17} />新建自动化任务
        </button>
        <button className={nav(page === "automation")} onClick={() => onNavigate("automation")}>
          <ListChecks size={17} />任务中心
          <small>{tasks.filter(t => t.kind === "campaign" && ["pending","running","settling"].includes(t.status)).length} 运行中</small>
        </button>
        <button className={nav(page === "tasks" && !selectedTaskId)} onClick={() => onNavigate("tasks")}>
          <History size={17} />历史会话
        </button>
        <button className={nav(page === "schedules")} onClick={() => onNavigate("schedules")}>
          <CalendarClock size={17} />定时任务
        </button>
        <button className="nav-btn" onClick={() => onSettings("extensions")}>
          <Puzzle size={17} />插件与 MCP
        </button>
        <button className={nav(page === "usage")} onClick={() => onNavigate("usage")}>
          <BarChart3 size={17} />用量与诊断
        </button>
        <details className="recent" open>
          <summary>最近 <ChevronRight size={14} /></summary>
          {!tasks.length && <small>暂无会话</small>}
          {tasks.slice(0, 12).map(t => (
            <button key={t.task_id} className={nav(selectedTaskId === t.task_id)}
              onClick={() => onNavigate("tasks", t.task_id)} title={t.objective || t.title}>
              {t.kind === "campaign" ? <Zap size={14} /> : <MessageSquare size={14} />}
              <span className="grow">{t.title || t.objective || t.task_id}</span>
              <span className={"dot status-" + t.status} title={statusLabel(t.status)} />
            </button>
          ))}
        </details>
        <button className="nav-btn preferences-link" onClick={() => onSettings("general")}>
          <Settings size={17} /><span className="grow">设置</span>
          <small>{health?.version === "demo" ? "只读预览" : health?.ok ? "已连接" : "未连接"}</small>
        </button>
      </aside>
    </>
  );
}
