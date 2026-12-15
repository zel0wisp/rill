import { useEffect, useRef, useMemo, useState, type KeyboardEvent } from "react";
import {
  Check,
  Download,
  FileText,
  FolderOpen,
  PanelRight,
  ArrowUp,
  Sparkles,
  Plus,
  ChevronRight,
  Ellipsis,
  Copy,
  List,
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
import { WorkProgress, describeEvent, isProgressEvent } from "./WorkProgress";
import { UsagePopover } from "./UsagePopover";

function displayState(value: string) {
  const labels: Record<string, string> = { active: "进行中", proved: "已通过", pending: "待处理", done: "已完成" };
  return labels[value] ?? statusLabel(value);
}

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
  { key: "/steer", label: "/steer <成员> <指令>", hint: "向指定 团队成员发送实时纠偏" },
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

  const keyEvents = useMemo(() => events.filter(isProgressEvent), [events]);
  const [menu, setMenu] = useState<"index" | "more" | null>(null);
  const toolbar = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const stream = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!menu) return;
    const outside = (e: PointerEvent) => {
      if (!toolbar.current?.contains(e.target as Node)) setMenu(null);
    };
    const escape = (e: globalThis.KeyboardEvent) => {
      if (e.key === "Escape") setMenu(null);
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("keydown", escape);
    };
  }, [menu]);

  async function copy(value: string) {
    setMenu(null);
    try {
      await navigator.clipboard.writeText(value);
      onToast("已复制到剪贴板");
    } catch {
      onToast("浏览器未允许复制，请检查剪贴板权限");
    }
  }

  function exportSession() {
    setMenu(null);
    downloadText(task.task_id + "-export.json", JSON.stringify({ task, goal, events }, null, 2), "application/json");
    onToast("已导出会话 JSON");
  }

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
      exportSession();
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
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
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
            <strong>主会话</strong>
            {goal && <span className="tag">目标 v{goal.version}</span>}
          </div>
          <div className="row session-tools" ref={toolbar}>
            <button className="btn-icon" aria-label="会话目录" title="会话目录" aria-expanded={menu === "index"}
              onClick={() => setMenu(menu === "index" ? null : "index")}><List size={17} /></button>
            <button className="btn-icon" aria-label="更多操作" title="更多操作" aria-expanded={menu === "more"}
              onClick={() => setMenu(menu === "more" ? null : "more")}><Ellipsis size={18} /></button>
            {menu && <div className="session-popover">
              {menu === "index" ? <>
                <small>会话目录</small>
                {["当前目标", "执行动态", "最新记录"].map((label, i) => (
                  <button key={label} onClick={() => {
                    const box = stream.current;
                    if (box) box.scrollTop = i === 2 ? box.scrollHeight : i === 1 ? (box.querySelector<HTMLElement>(".agent-msg")?.offsetTop ?? 0) : 0;
                    setMenu(null);
                  }}>{label}</button>
                ))}
              </> : <>
                <button onClick={() => void copy(["# " + task.title, task.objective, ...keyEvents.map(ev => "- " + formatClock(ev.ts) + " " + describeEvent(ev))].join("\n\n"))}><Copy size={15}/>复制会话摘要为 Markdown</button>
                <button onClick={exportSession}><Download size={15}/>下载会话记录 JSON</button>
                <button onClick={() => void copy(task.task_id)}><Copy size={15}/>复制任务 ID</button>
              </>}
            </div>}
            <button
              className="btn-icon"
              aria-label="切换工作区"
              aria-expanded={drawerOpen}
              title="切换工作区"
              onClick={() => setDrawerOpen((v) => !v)}
            >
              <PanelRight size={15} />
            </button>
          </div>
        </div>

        <div className="chat-stream" ref={stream}>
          <div className="bubble" aria-label="当前目标">{task.objective}</div>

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
            <WorkProgress key={task.task_id} events={events} task={task} />
            <div className="work-links">
              <button onClick={() => onSwitchTab("graph")}>
                <Workflow size={14} />探索双图
              </button>
              <button onClick={() => onSwitchTab("files")}>
                <FolderOpen size={14} />文件与产物 ({artifacts.length})
              </button>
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
            ref={input}
            rows={2}
            aria-label="会话输入"
            placeholder="输入消息，按 / 查看指令"
            value={draft}
            onChange={(e) => {
              setDraft(e.target.value);
              setPicked(0);
            }}
            onKeyDown={onKeyDown}
          />
          <div className="compose-tools">
              <button
                className="composer-tool"
                aria-label="查看指令"
                title="查看指令"
                disabled={!!draft.trim()}
                onClick={() => {setDraft("/"); setPicked(0); input.current?.focus();}}
              >
                <Plus size={18}/>
              </button>
            <span className="model-name" title={task.model_id || task.provider_alias}>
              <Sparkles size={15}/><span>{task.model_id || task.provider_alias || "默认模型"}</span>
            </span>
            <span className="compose-hint">{teamMembers.length && isActiveStatus(task.status) ? "发送给 " + teamMembers[0].name : goal ? "直接输入将修改目标" : "指令模式"}</span>
            <UsagePopover key={task.task_id} task={task} />
            <button
              className="compose-send"
              aria-label="执行"
              title="执行 (Enter)"
              disabled={busy || !draft.trim()}
              onClick={() => void executeInput()}
            >
              <ArrowUp size={19} />
            </button>
          </div>
        </div>
      </div>

      {drawerOpen ? (
        <div className="side-drawer">
          <div className="spread">
            <strong>工作区</strong>
            <button className="btn-icon" onClick={() => setDrawerOpen(false)} aria-label="收起侧栏">
              <X size={14} />
            </button>
          </div>

          {goal ? (
            <details className="drawer-section" open>
              <summary className="spread">
                <span className="row" style={{ gap: 6 }}>
                  <Target size={14} style={{ color: "var(--accent)" }} />
                  <strong>目标 v{goal.version}</strong>
                </span>
                <span className="tag">{displayState(goal.status)}</span>
              <ChevronRight size={14}/></summary>
              {goal.criteria.length === 0 ? (
                <small>暂无验收标准</small>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                  {goal.criteria.map((c) => (
                    <div key={c.id} className="spread" style={{ fontSize: 12 }}>
                      <span>{c.description || c.id}</span>
                      <span className="tag">{displayState(c.status)}</span>
                    </div>
                  ))}
                </div>
              )}
            </details>
          ) : null}

          <details className="drawer-section" open>
              <summary className="spread">
              <span className="row" style={{ gap: 6 }}>
                <FileText size={14} style={{ color: "var(--blue)" }} />
                <strong>会话产物</strong>
              </span>
              <small>{artifacts.length} 个</small>
            <ChevronRight size={14}/></summary>
            {artifacts.length === 0 ? (
              <small>暂无文件</small>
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
          </details>

          <details className="drawer-section" open>
            <summary className="spread">
              <span className="row" style={{ gap: 6 }}>
                <Users size={14} style={{ color: "var(--green)" }} />
                <strong>团队成员</strong>
              </span>
              <small>{teamMembers.length} 名</small>
              <ChevronRight size={14}/>
            </summary>
            {teamMembers.length === 0 ? (
              <small>暂无团队成员</small>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                {teamMembers.map((m) => (
                  <div key={m.name} className="spread" style={{ fontSize: 12 }}>
                    <span className="mono">{m.name}</span>
                    <span className="tag">{displayState(m.status || "done")}</span>
                  </div>
                ))}
              </div>
            )}
          </details>
        </div>
      ) : null}
    </div>
  );
}
