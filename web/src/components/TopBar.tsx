import { Menu, Plus, Radio, RefreshCw, Search } from "lucide-react";
import type { SseConnectionState } from "../api";
import type { PageId } from "../types";

interface TopBarProps {
  page: PageId;
  taskTitle?: string;
  sseState?: SseConnectionState | null;
  lastSeq?: number;
  onOpenMobile: () => void;
  onOpenSearch: () => void;
  onOpenCreate: () => void;
  onRefresh: () => void;
}

const PAGE_TITLES: Record<PageId, string> = {
  automation: "自动化任务",
  new: "新聊天",
  tasks: "历史会话",
  usage: "用量与诊断",
  schedules: "定时任务",
};

export function TopBar({
  page,
  taskTitle,
  sseState,
  lastSeq,
  onOpenMobile,
  onOpenSearch,
  onOpenCreate,
  onRefresh,
}: TopBarProps) {
  if (page === "new") return (
    <button className="btn-icon mobile-only new-menu" aria-label="打开导航" onClick={onOpenMobile}>
      <Menu size={19} />
    </button>
  );
  return (
    <header className="topbar">
      <button className="btn-icon mobile-only" aria-label="打开导航" onClick={onOpenMobile}>
        <Menu size={18} />
      </button>
      <div className="row" style={{ minWidth: 0 }}>
        <span className="muted">{PAGE_TITLES[page]}</span>
        {taskTitle ? (
          <>
            <span className="muted">/</span>
            <strong
              style={{
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
                maxWidth: "30vw",
              }}
            >
              {taskTitle}
            </strong>
          </>
        ) : null}
      </div>

      <span className="push" />

      {sseState && sseState !== "closed" ? (
        <span
          className="tag mono"
          style={{
            color: sseState === "live" ? "var(--green)" : "var(--amber)",
          }}
          title="实时 SSE 事件流连接状态"
        >
          <Radio size={13} />
          {sseState === "live" ? `SSE Live · #${lastSeq ?? 0}` : "SSE 重连中…"}
        </span>
      ) : null}

      <button className="btn-edge" onClick={onOpenSearch} title="搜索任务 (Ctrl+K)">
        <Search size={15} />
        <span className="muted">搜索任务 · Ctrl K</span>
      </button>

      <button className="btn-icon btn-edge" onClick={onRefresh} title="刷新数据" aria-label="刷新数据">
        <RefreshCw size={15} />
      </button>

      <button className="btn-edge" aria-label="创建新聊天" onClick={onOpenCreate}>
        <Plus size={15} />
        <span>新聊天</span>
      </button>
    </header>
  );
}
