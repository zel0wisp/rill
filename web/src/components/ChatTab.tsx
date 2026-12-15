import { useMemo, useState, type KeyboardEvent } from "react";
import {
  Check,
  Download,
  FileText,
  FolderOpen,
  PanelRight,
  Send,
  Sparkles,
  Square,
  Target,
  Users,
  Workflow,
  X,
} from "lucide-react";
import type {
  GoalDocument,
  RillEvent,
  TaskArtifact,
  TaskRecord,
  TaskTabId,
  TeamMember,
} from "../types";
import { downloadText, formatBytes, formatClock, isActiveStatus, statusLabel } from "../utils";

interface ChatTabProps {
  task: TaskRecord;
  goal: GoalDocument | null;
  events: RillEvent[];
  artifacts: TaskArtifact[];
  teamMembers: TeamMember[];
  onSwitchTab: (tab: TaskTabId) => void;
  onApproveGoal: (approve: boolean, note: string) => Promise<void>;
  onReviseGoal: (objective: string, note: string) => Promise<void>;
  onSteerMember: (member: string, message: string) => Promise<void>;
  onStopTask: () => Promise<void>;
  onPreviewFile: (path: string, root: "workdir" | "session") => Promise<void>;
  onToast: (msg: string) => void;
}

interface SlashCmd {
  key: string;
  label: string;
  hint: string;
}

const SLASH_CMDS: SlashCmd[] = [
  { key: "/goal", label: "/goal <新目标>", hint: "修订权威任务目标并更新版本" },
  { key: "/steer", label: "/steer <成员> <指令>", hint: "向指定 Team 成员发送实时纠偏" },
  { key: "/graph", label: "/graph", hint: "切换到探索 × 资产双图" },
  { key: "/files", label: "/files", hint: "打开右侧工作区产物与文件面板" },
  { key: "/stop", label: "/stop", hint: "向运行中任务发送优雅停止信号" },
  { key: "/export", label: "/export", hint: "导出当前任务快照与事件 JSON" },
];

export function ChatTab({
  task,
  goal,
  events,
  artifacts,
  teamMembers,
  onSwitchTab,
  onApproveGoal,
  onReviseGoal,
  onSteerMember,
  onStopTask,
  onPreviewFile,
  onToast,
}: ChatTabProps) {
  const [draft, setDraft] = useState("");
  const [picked, setPicked] = useState(0);
  const [drawerOpen, setDrawerOpen] = useState(true);
  const [decisionNote, setDecisionNote] = useState("");
  const [busy, setBusy] = useState(false);

  const slashQuery = useMemo(() => {
    const trimmed = draft.trimStart();
    if (!trimmed.startsWith("/")) return null;
    const firstWord = trimmed.split(/\s+/)[0].toLowerCase();
    if (trimmed.includes(" ")) return null;
    return firstWord;
  }, [draft]);

  const matchedCmds = useMemo(() => {
    if (slashQuery === null) return [];
    return SLASH_CMDS.filter(
      (c) => c.key.includes(slashQuery) || c.hint.toLowerCase().includes(slashQuery.slice(1)),
    );
  }, [slashQuery]);

  const pendingProposal =
    goal?.proposed_revision && goal.proposed_revision.status === "pending_user_confirmation"
      ? goal.proposed_revision
      : null;

  const keyEvents = useMemo(
    () =>
      events.filter((ev) =>
        [
          "task.status_changed",
          "task.stop_requested",
          "task.completed",
          "task.failed",
          "task.stopped",
          "turn.started",
          "tool.called",
          "wave.started",
          "wave.finished",
          "goal.proposal_submitted",
          "goal.proposal_decided",
          "goal.revised",
          "goal.criterion_proved",
          "goal.blocked",
          "team.spawned",
          "team.steered",
          "verifier.checked",
          "stuck.detected",
          "settlement.started",
          "settlement.finished",
        ].includes(ev.type),
      ),
    [events],
  );

  const handleDecision = async (approve: boolean) => {
    setBusy(true);
    try {
      await onApproveGoal(approve, decisionNote.trim());
      setDecisionNote("");
    } finally {
      setBusy(false);
    }
  };

  const executeInput = async () => {
    const text = draft.trim();
    if (!text) return;

    if (text === "/graph") {
      setDraft("");
      onSwitchTab("graph");
      return;
    }
    if (text === "/files") {
      setDraft("");
      setDrawerOpen(true);
      return;
    }
    if (text === "/stop") {
      setDraft("");
      await onStopTask();
      return;
    }
    if (text === "/export") {
      setDraft("");
      downloadText(
        `${task.task_id}-export.json`,
        JSON.stringify({ task, goal, events }, null, 2),
        "application/json",
      );
      onToast("已导出任务与事件快照 JSON");
      return;
    }
    if (text.startsWith("/goal ")) {
      const nextObj = text.slice(6).trim();
      if (!nextObj) return;
      setBusy(true);
      try {
        await onReviseGoal(nextObj, "revised from workbench chat");
        setDraft("");
      } finally {
        setBusy(false);
      }
      return;
    }
    if (text.startsWith("/steer ")) {
      const rest = text.slice(7).trim();
      const firstSpace = rest.indexOf(" ");
      if (firstSpace <= 0) {
        onToast("用法：/steer <成员名> <纠偏指令>");
        return;
      }
      const member = rest.slice(0, firstSpace).trim();
      const msg = rest.slice(firstSpace + 1).trim();
      setBusy(true);
      try {
        await onSteerMember(member, msg);
        setDraft("");
      } finally {
        setBusy(false);
      }
      return;
    }

    // Default behavior: if team has an active member, steer first member; otherwise revise goal when goal exists
    if (teamMembers.length > 0 && isActiveStatus(task.status)) {
      setBusy(true);
      try {
        await onSteerMember(teamMembers[0].name, text);
        setDraft("");
      } finally {
        setBusy(false);
      }
      return;
    }
    if (goal) {
      setBusy(true);
      try {
        await onReviseGoal(text, "updated objective from workbench");
        setDraft("");
      } finally {
        setBusy(false);
      }
      return;
    }
    onToast("请使用 /goal、/steer、/stop、/graph 或 /export 指令操作当前任务。");
  };

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (matchedCmds.length > 0) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setPicked((p) => (p + 1) % matchedCmds.length);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setPicked((p) => (p - 1 + matchedCmds.length) % matchedCmds.length);
        return;
      }
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        const chosen = matchedCmds[picked] || matchedCmds[0];
        if (chosen) {
          if (chosen.key === "/goal" || chosen.key === "/steer") {
            setDraft(`${chosen.key} `);
          } else {
            setDraft(chosen.key);
            window.setTimeout(() => {
              void executeInput();
            }, 0);
          }
        }
        return;
      }
    }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      void executeInput();
    }
  };

  return (
    <div className="chat-layout">
      <div className="chat-thread">
        <div className="spread" style={{ padding: "10px 14px", borderBottom: "1px solid var(--border)" }}>
          <div className="row">
            <Sparkles size={15} style={{ color: "var(--accent)" }} />
            <strong>主会话与目标治理</strong>
            <span className="tag">{task.provider_alias || "default"}</span>
          </div>
          <div className="row">
            <button
              className="btn-icon btn-edge"
              title="切换工作区侧栏"
              onClick={() => setDrawerOpen((v) => !v)}
            >
              <PanelRight size={15} />
            </button>
          </div>
        </div>

        <div className="chat-stream">
          <div className="bubble">
            <div style={{ fontSize: 11, color: "var(--accent)", marginBottom: 4 }}>
              AUTHORITATIVE GOAL {goal ? `· v${goal.version}` : ""}
            </div>
            {task.objective}
          </div>

          {pendingProposal ? (
            <div className="proposal-banner">
              <div className="spread wrap" style={{ marginBottom: 8 }}>
                <div className="row">
                  <Target size={16} style={{ color: "var(--amber)" }} />
                  <strong>Agent 提出了目标修订提案（等待人工审批）</strong>
                </div>
                <span className="tag status-waiting_approval">基于 v{pendingProposal.base_version}</span>
              </div>
              <p style={{ marginBottom: 8 }}>理由：{pendingProposal.rationale}</p>
              {pendingProposal.proposed_objective ? (
                <div style={{ marginBottom: 6 }}>
                  <small>建议目标：</small>
                  <div style={{ fontWeight: 600 }}>{pendingProposal.proposed_objective}</div>
                </div>
              ) : null}
              {pendingProposal.proposed_scope && pendingProposal.proposed_scope.length > 0 ? (
                <div style={{ marginBottom: 10 }}>
                  <small>建议授权范围：</small>
                  <span className="mono" style={{ fontSize: 12 }}>
                    {" "}
                    {pendingProposal.proposed_scope.join(", ")}
                  </span>
                </div>
              ) : null}
              <div className="row wrap">
                <input
                  className="field-input grow"
                  placeholder="审批备注（可选）"
                  value={decisionNote}
                  onChange={(e) => setDecisionNote(e.target.value)}
                />
                <button
                  className="btn-success"
                  disabled={busy}
                  onClick={() => void handleDecision(true)}
                >
                  <Check size={14} />
                  <span>批准修订</span>
                </button>
                <button
                  className="btn-danger"
                  disabled={busy}
                  onClick={() => void handleDecision(false)}
                >
                  <X size={14} />
                  <span>拒绝保持原目标</span>
                </button>
              </div>
            </div>
          ) : null}

          <div className="agent-msg">
            <div className="row" style={{ marginBottom: 8 }}>
              <Sparkles size={15} style={{ color: "var(--accent)" }} />
              <strong>Rill Runtime</strong>
              <small>
                {statusLabel(task.status)} · {events.length} 条结构化事件
              </small>
            </div>

            {keyEvents.length === 0 ? (
              <p className="muted">等待运行事件流入…</p>
            ) : (
              <details open>
                <summary style={{ cursor: "pointer", marginBottom: 8 }}>
                  执行过程事件 · {keyEvents.length} 步
                </summary>
                <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                  {keyEvents.slice(-30).map((ev) => (
                    <div
                      key={ev.seq}
                      className="row"
                      style={{
                        padding: "6px 10px",
                        borderRadius: 8,
                        background: "var(--bg)",
                        fontSize: 13,
                      }}
                    >
                      <span className="mono muted">#{ev.seq}</span>
                      <span className="mono muted">{formatClock(ev.ts)}</span>
                      <span className="tag mono">{ev.type}</span>
                      <span className="muted grow" style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                        {Object.keys(ev.payload || {}).length > 0
                          ? JSON.stringify(ev.payload)
                          : ev.actor}
                      </span>
                    </div>
                  ))}
                </div>
              </details>
            )}

            <div className="row wrap" style={{ marginTop: 12 }}>
              <button className="btn-edge" onClick={() => onSwitchTab("graph")}>
                <Workflow size={14} />
                <span>打开探索双图</span>
              </button>
              <button className="btn-edge" onClick={() => onSwitchTab("files")}>
                <FolderOpen size={14} />
                <span>产物与文件 ({artifacts.length})</span>
              </button>
              {isActiveStatus(task.status) ? (
                <button className="btn-danger" onClick={() => void onStopTask()}>
                  <Square size={14} />
                  <span>请求停止</span>
                </button>
              ) : null}
            </div>
          </div>
        </div>

        <div className="composer">
          {matchedCmds.length > 0 ? (
            <div className="cmd-popup">
              {matchedCmds.map((c, idx) => (
                <button
                  key={c.key}
                  className={idx === picked ? "picked" : ""}
                  onClick={() => {
                    if (c.key === "/goal" || c.key === "/steer") {
                      setDraft(`${c.key} `);
                    } else {
                      setDraft(c.key);
                      window.setTimeout(() => void executeInput(), 0);
                    }
                  }}
                >
                  <span className="mono">{c.label}</span>
                  <small>{c.hint}</small>
                </button>
              ))}
            </div>
          ) : null}

          <textarea
            rows={2}
            placeholder="输入 / 调用指令（/goal 修订目标、/steer 纠偏团队、/stop 停止、/graph 双图、/export 导出）"
            value={draft}
            onChange={(e) => {
              setDraft(e.target.value);
              setPicked(0);
            }}
            onKeyDown={onKeyDown}
          />
          <div className="spread">
            <div className="row">
              <button
                className="btn-edge"
                style={{ padding: "4px 9px", fontSize: 12 }}
                onClick={() => setDraft("/")}
              >
                / 指令
              </button>
              <button
                className="btn-edge"
                style={{ padding: "4px 9px", fontSize: 12 }}
                onClick={() => {
                  downloadText(
                    `${task.task_id}-export.json`,
                    JSON.stringify({ task, goal, events }, null, 2),
                    "application/json",
                  );
                  onToast("已导出会话 JSON");
                }}
              >
                <Download size={12} />
                <span>导出</span>
              </button>
            </div>
            <button
              className="btn-primary"
              disabled={busy || !draft.trim()}
              onClick={() => void executeInput()}
            >
              <Send size={14} />
              <span>执行</span>
            </button>
          </div>
        </div>
      </div>

      {drawerOpen ? (
        <div className="side-drawer">
          <div className="spread">
            <strong>工作区侧栏</strong>
            <button className="btn-icon" onClick={() => setDrawerOpen(false)} aria-label="收起侧栏">
              <X size={14} />
            </button>
          </div>

          {goal ? (
            <div className="box" style={{ padding: 12 }}>
              <div className="spread" style={{ marginBottom: 6 }}>
                <span className="row" style={{ gap: 6 }}>
                  <Target size={14} style={{ color: "var(--accent)" }} />
                  <strong>Goal v{goal.version}</strong>
                </span>
                <span className="tag">{goal.status}</span>
              </div>
              {goal.criteria.length === 0 ? (
                <small>暂无声明式验收标准</small>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                  {goal.criteria.map((c) => (
                    <div key={c.id} className="spread" style={{ fontSize: 12 }}>
                      <span className="mono">{c.id}</span>
                      <span className="tag">{c.status}</span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          ) : null}

          <div className="box" style={{ padding: 12 }}>
            <div className="spread" style={{ marginBottom: 8 }}>
              <span className="row" style={{ gap: 6 }}>
                <FileText size={14} style={{ color: "var(--blue)" }} />
                <strong>会话产物</strong>
              </span>
              <small>{artifacts.length} 个</small>
            </div>
            {artifacts.length === 0 ? (
              <small>尚无落盘产物文件</small>
            ) : (
              <div className="file-list">
                {artifacts.slice(0, 8).map((a) => (
                  <button
                    key={a.path}
                    className="file-item"
                    onClick={() => void onPreviewFile(a.path, a.root)}
                  >
                    <span className="mono" style={{ fontSize: 12 }}>
                      {a.path}
                    </span>
                    <small>{formatBytes(a.size_bytes)}</small>
                  </button>
                ))}
              </div>
            )}
          </div>

          <div className="box" style={{ padding: 12 }}>
            <div className="spread" style={{ marginBottom: 8 }}>
              <span className="row" style={{ gap: 6 }}>
                <Users size={14} style={{ color: "var(--green)" }} />
                <strong>Team 成员</strong>
              </span>
              <small>{teamMembers.length} 名</small>
            </div>
            {teamMembers.length === 0 ? (
              <small>当前任务未派生 Team 成员</small>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                {teamMembers.map((m) => (
                  <div key={m.name} className="spread" style={{ fontSize: 12 }}>
                    <span className="mono">{m.name}</span>
                    <span className="tag">{m.status || "done"}</span>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      ) : null}
    </div>
  );
}
