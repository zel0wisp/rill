import { Square } from "lucide-react";
import type {
  DualGraphDTO,
  GoalDocument,
  RillEvent,
  TaskArtifact,
  TaskSnapshot,
  TaskTabId,
  TeamMember,
} from "../types";
import { formatCost, formatDateTime, formatDuration, isActiveStatus, statusLabel } from "../utils";
import { ActivityTimelineView, ArtifactsView, RawEventsView, TeamSteerView } from "./ActivityTab";
import { ChatTab } from "./ChatTab";
import { DualGraphTab } from "./DualGraphTab";

interface TaskDetailPageProps {
  snapshot: TaskSnapshot;
  tab: TaskTabId;
  events: RillEvent[];
  draft: string;
  setDraft: (value: string) => void;
  graph: DualGraphDTO | null;
  goal: GoalDocument | null;
  teamMembers: TeamMember[];
  artifacts: TaskArtifact[];
  onSwitchTab: (tab: TaskTabId) => void;
  onControl: (action: "pause" | "resume") => Promise<void>;
  onConvert: () => void;
  onAccept: () => Promise<void>;
  onSendMessage: (message: string) => Promise<boolean>;
  onStopTask: () => Promise<boolean>;
  onApproveGoal: (approve: boolean, note: string) => Promise<boolean>;
  onReviseGoal: (objective: string, note: string) => Promise<boolean>;
  onSteerMember: (member: string, message: string) => Promise<boolean>;
  onRefreshGraph: () => Promise<void>;
  onPreviewFile: (path: string, root: "workdir" | "session") => Promise<void>;
  onToast: (msg: string) => void;
}

const TABS: { id: TaskTabId; label: string }[] = [
  { id: "chat", label: "主会话" },
  { id: "activity", label: "活动记录" },
  { id: "graph", label: "探索双图" },
  { id: "team", label: "团队协作" },
  { id: "files", label: "文件与产物" },
  { id: "raw", label: "原始事件流" },
];

export function TaskDetailPage({
  snapshot,
  tab,
  events,
  draft,
  setDraft,
  graph,
  goal,
  teamMembers,
  artifacts,
  onSwitchTab,
  onControl, onConvert, onAccept, onSendMessage,
  onStopTask,
  onApproveGoal,
  onReviseGoal,
  onSteerMember,
  onRefreshGraph,
  onPreviewFile,
  onToast,
}: TaskDetailPageProps) {
  const { task } = snapshot;
  const automatic = task.interaction_mode === "autonomous";
  const review = automatic && task.status === "waiting_approval" &&
    task.summary?.outcome?.acceptance?.status === "needs_human" &&
    task.summary.raw_status === "completed_by_model" && !goal?.proposed_revision?.status?.startsWith("pending") &&
    goal?.status !== "needs_clarification";
  const active = isActiveStatus(task.status);
  const canStop = active || task.status === "paused" || task.status === "waiting_approval" || task.status === "blocked";

  return (
    <div>
      <div className="spread wrap">
        <div className="row wrap">
          <h1>{task.title || task.task_id}</h1>
          <span className={`tag status-${task.status}`}>
            <span className="dot" />
            {statusLabel(task.status)}
          </span>
          <span className="tag">{automatic ? "自动化任务" : task.kind === "run" ? "聊天" : "多轮任务"}</span>
          <span className="tag">{task.profile === "neutral" ? "通用" : task.profile}</span>
          {task.summary?.cancel_requested && !task.summary?.cancel_acknowledged ? (
            <span className="tag status-waiting_approval">已请求停止，等待执行器确认…</span>
          ) : null}
        </div>

        <div className="row">
          <span className="mono muted">{task.task_id}</span>
          {task.kind === "run" && <button className="btn-edge" onClick={onConvert}>转为自动化任务</button>}
          {automatic && ["running", "settling"].includes(task.status) &&
            <button className="btn-edge" onClick={() => void onControl("pause")}>暂停</button>}
          {automatic && ["paused", "failed", "blocked", "stopped"].includes(task.status) &&
            <button className="btn-primary" onClick={() => void onControl("resume")}>继续任务</button>}
          {canStop ? (
            <button className="btn-danger" onClick={() => void onStopTask()}>
              <Square size={14} />
              <span>停止任务</span>
            </button>
          ) : null}
        </div>
      </div>

      {automatic && <section className="automation-summary">
        <div className="spread wrap">
          <strong>当前目标</strong>
          <div className="row wrap">
            <span>{events.filter(e => e.type === "wave.finished").length} 个周期已结束</span>
            <span>预算 {formatCost(task.max_cost_usd, true)}</span>
            {review && <button className="btn-primary" onClick={() => void onAccept()}>确认验收</button>}
          </div>
        </div>
        <p>{goal?.objective || task.objective}</p>
        <div className="row wrap">
          {goal?.criteria.map(c => <span key={c.id} className="tag">
            {c.kind === "human_review" ? "人工验收" : c.kind === "json_valid" ? "有效 JSON" : "文件非空"} {c.path}
          </span>)}
          <span>{task.status_reason}</span>
          {artifacts.some(a => a.path === "handoff_latest.md") &&
            <button className="btn-edge" onClick={() => void onPreviewFile("handoff_latest.md", "session")}>查看最新交付</button>}
        </div>
      </section>}
      <nav className="tabbar">
        {TABS.map((t) => (
          <button key={t.id} className={tab === t.id ? "on" : ""} onClick={() => onSwitchTab(t.id)}>
            {automatic && t.id === "chat" ? "任务进展" : t.label}
          </button>
        ))}
      </nav>

      {tab === "chat" ? (
        <ChatTab
          task={task}
          goal={goal}
          events={events}
          draft={draft}
          setDraft={setDraft}
          artifacts={artifacts}
          teamMembers={teamMembers}
          onSwitchTab={onSwitchTab}
          onSendMessage={onSendMessage}
          onApproveGoal={onApproveGoal}
          onReviseGoal={onReviseGoal}
          onSteerMember={onSteerMember}
          onStopTask={onStopTask}
          onPreviewFile={onPreviewFile}
          onToast={onToast}
        />
      ) : (
        <div className="detail-grid">
          <div style={{ minWidth: 0 }}>
            {tab === "activity" ? <ActivityTimelineView events={events} /> : null}
            {tab === "graph" ? (
              <DualGraphTab
                graph={graph}
                events={events}
                onRefreshGraph={onRefreshGraph}
                onPreviewFile={onPreviewFile}
              />
            ) : null}
            {tab === "team" ? <TeamSteerView members={teamMembers} onSteer={onSteerMember} /> : null}
            {tab === "files" ? <ArtifactsView artifacts={artifacts} onPreviewFile={onPreviewFile} /> : null}
            {tab === "raw" ? <RawEventsView taskId={task.task_id} events={events} /> : null}
          </div>

          <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
            <div className="box">
              <h2 style={{ marginBottom: 10 }}>运行概览</h2>
              <div className="metric-big" style={{ fontSize: 26 }}>
                {formatCost(task.summary?.cost_usd, task.summary?.cost_known ?? true)}
              </div>
              <small>
                预算上限：{task.max_cost_usd !== null && task.max_cost_usd !== undefined ? `$${task.max_cost_usd}` : "未限"}
              </small>
              <hr />
              <div style={{ display: "flex", flexDirection: "column", gap: 8, fontSize: 13 }}>
                <div className="spread">
                  <span className="muted">模型</span>
                  <strong className="mono">{task.provider_alias || task.model_id || "default"}</strong>
                </div>
                <div className="spread">
                  <span className="muted">沙箱</span>
                  <span className="mono">
                    {task.sandbox}
                    {task.airgap ? " · airgap" : ""}
                  </span>
                </div>
                <div className="spread">
                  <span className="muted">轮次 / 耗时</span>
                  <span className="mono">
                    {task.summary?.turns ?? "-"} / {formatDuration(task.summary?.elapsed_s)}
                  </span>
                </div>
                <div className="spread">
                  <span className="muted">事件数</span>
                  <span className="mono">
                    {events.length} (seq #{snapshot.last_seq})
                  </span>
                </div>
                <div className="spread">
                  <span className="muted">原因</span>
                  <span style={{ textAlign: "right" }}>{task.status_reason || "-"}</span>
                </div>
              </div>
            </div>

            <div className="box">
              <h2 style={{ marginBottom: 8 }}>生命周期流转</h2>
              <div style={{ display: "flex", flexDirection: "column", gap: 6, fontSize: 12 }}>
                {(task.transitions || []).slice(-6).map((tr, i) => (
                  <div key={`${tr.ts}-${i}`} className="spread">
                    <span className="mono">
                      {tr.from} → {tr.to}
                    </span>
                    <small>{formatDateTime(tr.ts)}</small>
                  </div>
                ))}
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
