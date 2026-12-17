import { useCallback, useEffect, useRef, useState } from "react";
import { ChevronLeft, ChevronRight, Layers, Plus } from "lucide-react";
import type { TaskListItem, TaskListQuery, TaskListResponse } from "../types";
import { formatCost, formatDuration, isActiveStatus, statusLabel } from "../utils";

interface OverviewPageProps {
  automation?: boolean;
  /**
   * Server-side page fetcher. Filtering and pagination happen on the backend so the
   * list stays correct beyond the first 100 tasks.
   */
  fetchPage: (query: TaskListQuery) => Promise<TaskListResponse>;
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

const PAGE_SIZE = 25;

export function OverviewPage({
  automation,
  fetchPage,
  onSelectTask,
  onCreateTask,
}: OverviewPageProps) {
  const [filter, setFilter] = useState("all");
  const [query, setQuery] = useState("");
  const [debouncedQuery, setDebouncedQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [data, setData] = useState<TaskListResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const requestSeq = useRef(0);

  useEffect(() => {
    const t = window.setTimeout(() => setDebouncedQuery(query), 300);
    return () => window.clearTimeout(t);
  }, [query]);

  useEffect(() => {
    setOffset(0);
  }, [filter, debouncedQuery, automation]);

  const load = useCallback(async (silent = false) => {
    const seq = ++requestSeq.current;
    if (!silent) setLoading(true);
    try {
      const res = await fetchPage({
        status: filter === "all" ? undefined : filter,
        group: automation ? "automation" : "history",
        q: debouncedQuery.trim() || undefined,
        limit: PAGE_SIZE,
        offset,
      });
      if (seq !== requestSeq.current) return;
      setData(res);
      setError("");
    } catch (err) {
      if (seq !== requestSeq.current) return;
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (seq === requestSeq.current) setLoading(false);
    }
  }, [fetchPage, filter, debouncedQuery, automation, offset]);

  useEffect(() => {
    void load();
  }, [load]);

  const tasks: TaskListItem[] = data?.tasks ?? [];
  const hasActive = tasks.some((t) => isActiveStatus(t.status));

  // Refresh the current page while tasks are in flight (only this page, nothing else).
  useEffect(() => {
    if (!hasActive) return;
    const timer = window.setInterval(() => void load(true), 5000);
    return () => window.clearInterval(timer);
  }, [hasActive, load]);

  const total = data?.total ?? 0;
  const from = total === 0 ? 0 : offset + 1;
  const to = offset + tasks.length;
  const hasPrev = offset > 0;
  const hasMore = Boolean(data?.has_more);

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

      <div className="spread wrap" style={{ marginBottom: 10, gap: 8 }}>
        <input
          className="field-input"
          style={{ maxWidth: 360, flex: "1 1 220px" }}
          placeholder="按标题、目标、任务 ID 或工作区搜索"
          aria-label="搜索任务"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <div className="row wrap">
          <small className="mono muted" aria-live="polite">
            {loading ? "加载中…" : `第 ${from}-${to} 条 / 共 ${total} 条`}
          </small>
          <button className="btn-edge" disabled={!hasPrev} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>
            <ChevronLeft size={14} />上一页
          </button>
          <button className="btn-edge" disabled={!hasMore} onClick={() => setOffset(offset + PAGE_SIZE)}>
            下一页<ChevronRight size={14} />
          </button>
        </div>
      </div>

      {error ? (
        <div className="box" role="alert" style={{ color: "var(--red, var(--amber))", marginBottom: 10 }}>
          加载失败：{error}
          <button className="btn-edge" style={{ marginLeft: 8 }} onClick={() => void load()}>重试</button>
        </div>
      ) : null}

      {tasks.length === 0 ? (
        <div className="box" style={{ textAlign: "center", padding: 36 }}>
          <p className="muted" style={{ marginBottom: 14 }}>
            {loading
              ? "正在加载任务…"
              : debouncedQuery || filter !== "all"
                ? "当前筛选条件下暂无匹配的任务。"
                : automation
                  ? "暂无任务。设定目标和预算后，Rill 会持续推进并等待验收。"
                  : "暂无会话。"}
          </p>
          {!automation && !debouncedQuery && filter === "all" ? (
            <button className="btn-primary" onClick={onCreateTask}>
              <Plus size={15} />
              <span>创建新聊天</span>
            </button>
          ) : null}
        </div>
      ) : (
        tasks.map((t) => (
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
