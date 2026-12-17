import { useCallback, useEffect, useRef, useState } from "react";
import { applyColors, resolveColors } from "./colors";
import {
  ApiError,
  api,
  getStoredToken,
  setStoredToken,
  subscribeTaskStream,
  type SseConnectionState,
} from "./api";
import { NewChat } from "./components/NewChat";
import { OverviewPage } from "./components/OverviewPage";
import { SettingsPage, type SettingsSection } from "./components/SettingsPage";
import { SchedulesPage } from "./components/SchedulesPage";
import { Sidebar } from "./components/Sidebar";
import { TaskDetailPage } from "./components/TaskDetailPage";
import {
  type ChatDraft,
  AuthModal,
  CreateTaskModal,
  FilePreviewModal,
  SearchModal,
} from "./components/TaskModals";
import { TopBar } from "./components/TopBar";
import { UsageDoctorPage } from "./components/UsageDoctorPage";
import type {
  CreateTaskInput,
  DoctorResponse,
  DualGraphDTO,
  FilePreviewResponse,
  GoalDocument,
  HealthResponse,
  ModelProfilePublic,
  PageId,
  ResolvedConfigResponse,
  RillEvent,
  TaskArtifact,
  TaskListItem,
  TaskSnapshot,
  TaskTabId,
  TeamMember,
  UiPrefs,
} from "./types";

const PREFS_KEY = "rill_workbench_prefs_v1";

function loadPrefs(): UiPrefs {
  const defaults: UiPrefs = { theme: "dark", fontSize: 14, compact: false, motion: true };
  try {
    const raw = localStorage.getItem(PREFS_KEY);
    if (!raw) return defaults;
    return { ...defaults, ...JSON.parse(raw) };
  } catch {
    return defaults;
  }
}

export function App() {
  const [prefs, setPrefs] = useState<UiPrefs>(loadPrefs);
  const [page, setPage] = useState<PageId>("new");
  const [settings, setSettings] = useState<SettingsSection | null>(null);
  const [draft, setDraft] = useState<ChatDraft>({ task: "", workdir: "" });
  const [taskDrafts, setTaskDrafts] = useState<Record<string, string>>({});
  const [loadFailed, setLoadFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  const currentTask = useRef<string | null>(null);
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [taskTab, setTaskTab] = useState<TaskTabId>("chat");
  const [mobileNavOpen, setMobileNavOpen] = useState(false);

  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [tasks, setTasks] = useState<TaskListItem[]>([]);
  const [models, setModels] = useState<ModelProfilePublic[]>([]);
  const [defaultModel, setDefaultModel] = useState("deepseek");
  const [config, setConfig] = useState<ResolvedConfigResponse | null>(null);
  const [doctor, setDoctor] = useState<DoctorResponse | null>(null);

  const [snapshot, setSnapshot] = useState<TaskSnapshot | null>(null);
  const [events, setEvents] = useState<RillEvent[]>([]);
  const [graph, setGraph] = useState<DualGraphDTO | null>(null);
  const [goal, setGoal] = useState<GoalDocument | null>(null);
  const [teamMembers, setTeamMembers] = useState<TeamMember[]>([]);
  const [artifacts, setArtifacts] = useState<TaskArtifact[]>([]);
  const [sseState, setSseState] = useState<SseConnectionState | null>(null);

  const [automate, setAutomate] = useState(false);
  const [conversion, setConversion] = useState<(CreateTaskInput & { followups: string[]; reference: string }) | null>(null);
  const [showCreate, setShowCreate] = useState(false);
  const [quickStarting, setQuickStarting] = useState(false);
  const [showSearch, setShowSearch] = useState(false);
  const [showAuth, setShowAuth] = useState(false);
  const [filePreview, setFilePreview] = useState<FilePreviewResponse | null>(null);
  const [toastMsg, setToastMsg] = useState("");

  const toast = useCallback((msg: string) => {
    setToastMsg(msg);
  }, []);

  useEffect(() => {
    if (!toastMsg) return;
    const t = window.setTimeout(() => setToastMsg(""), 2600);
    return () => window.clearTimeout(t);
  }, [toastMsg]);

  // Apply appearance preferences to body
  useEffect(() => {
    try {
      localStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
    } catch {
      // ignore
    }
    const media = window.matchMedia("(prefers-color-scheme: light)");
    const apply = () => {
      const light = prefs.theme === "light" || (prefs.theme === "system" && media.matches);
      document.body.className = [
        light ? "light" : "",
        prefs.compact ? "compact" : "",
        prefs.motion ? "" : "still",
      ]
        .filter(Boolean)
        .join(" ");
      document.body.style.setProperty("--fontsize", `${prefs.fontSize}px`);
      const scheme = light ? "light" : "dark";
      applyColors(resolveColors(prefs.colors, scheme), scheme);
    };
    apply();
    media.addEventListener("change", apply);
    return () => media.removeEventListener("change", apply);
  }, [prefs]);

  const handleApiError = useCallback(
    (err: unknown) => {
      if (err instanceof ApiError && err.status === 401) {
        setSettings(null);
        setShowAuth(true);
        toast("需要提供有效的 Workbench 访问令牌");
        return;
      }
      toast(err instanceof Error ? err.message : String(err));
    },
    [toast],
  );

  const refreshGlobal = useCallback(async () => {
    try {
      const h = await api.health();
      setHealth(h);
      const [tRes, mRes, cRes, dRes] = await Promise.all([
        api.listTasks({ limit: 100 }),
        api.listModels(),
        api.config(),
        api.doctor(),
      ]);
      setTasks(tRes.tasks);
      setModels(mRes.models);
      setDraft(prev => prev.provider && !mRes.models.some(m => m.alias === prev.provider)
        ? { ...prev, provider: undefined } : prev);
      setDefaultModel(mRes.default);
      setConfig(cRes);
      setDoctor(dRes);
    } catch (err) {
      handleApiError(err);
    }
  }, [handleApiError]);

  const refreshTaskDetail = useCallback(
    async (taskId: string) => {
      if (currentTask.current !== taskId) return;
      try {
        const [snap, evs, gr, tm, arts, goalRes] = await Promise.all([
          api.getTask(taskId),
          api.getTaskEvents(taskId, 0),
          api.getTaskGraph(taskId),
          api.getTaskTeam(taskId),
          api.listArtifacts(taskId),
          api.getTaskGoal(taskId).catch(() => null),
        ]);
        if (currentTask.current !== taskId) return;
        setSnapshot(snap);
        setEvents(prev => [...evs.events, ...prev.filter(e => e.seq > evs.last_seq)]);
        setGraph(gr);
        setTeamMembers(tm.members);
        setArtifacts(arts.artifacts);
        setGoal(goalRes?.goal ?? null);
        return evs.last_seq;
      } catch (err) {
        if (currentTask.current === taskId) handleApiError(err);
      }
    },
    [handleApiError],
  );

  useEffect(() => {
    void refreshGlobal();
  }, [refreshGlobal]);

  // An automation may progress while a different conversation owns the SSE stream.
  const watchBackground = page === "automation" || page === "schedules" || tasks.some(t =>
    t.kind === "campaign" && ["pending", "running", "settling"].includes(t.status));
  useEffect(() => {
    if (!watchBackground) return;
    let closed = false;
    let timer: number;
    const sync = async () => {
      try {
        const result = await api.listTasks({ limit: 100 });
        if (!closed) setTasks(result.tasks);
      } catch { /* The next poll retries without interrupting a conversation. */ }
      if (!closed) timer = window.setTimeout(sync, 5000);
    };
    void sync();
    return () => { closed = true; window.clearTimeout(timer); };
  }, [watchBackground]);

  // Subscribe to real-time SSE stream whenever a task is open
  useEffect(() => {
    if (page !== "tasks" || !selectedTaskId) {
      setSseState(null);
      return;
    }
    currentTask.current = selectedTaskId;
    setLoadFailed(false);
    setSnapshot(null);
    setEvents([]);
    let cancelled = false;
    let timer: number | undefined;
    let snapshotRequest = 0;
    const updateSnapshot = () => {
      const request = ++snapshotRequest;
      void api.getTask(selectedTaskId).then(s => {
        if (!cancelled && request === snapshotRequest) setSnapshot(s);
      }).catch(() => {});
    };
    let unsub: (() => void) | null = null;

    const boot = async () => {
      const afterSeq = await refreshTaskDetail(selectedTaskId);
      if (cancelled) return;
      if (afterSeq === undefined) {
        setLoadFailed(true);
        return;
      }
      unsub = subscribeTaskStream(selectedTaskId, {
        afterSeq,
        onStateChange: (st) => {
          if (!cancelled) setSseState(st);
        },
        onEvent: (ev) => {
          if (cancelled) return;
          setEvents((prev) => {
            if (prev.some((x) => x.seq === ev.seq)) return prev;
            return [...prev, ev];
          });
          if (["turn.started", "wave.finished", "budget.settled", "chat.assistant_message"].includes(ev.type) && timer === undefined) {
            timer = window.setTimeout(() => {
              timer = undefined;
              if (!cancelled) updateSnapshot();
            }, 400);
          }
          if (
            ev.type.startsWith("task.") ||
            ev.type.startsWith("goal.") ||
            ev.type.startsWith("team.") ||
            ev.type.startsWith("settlement.") ||
            ev.type === "graph.updated"
          ) {
            window.clearTimeout(timer);
            timer = undefined;
            updateSnapshot();
            void api.getTaskGraph(selectedTaskId).then((g) => !cancelled && setGraph(g)).catch(() => {});
            void api.getTaskGoal(selectedTaskId).then((g) => !cancelled && setGoal(g.goal)).catch(() => {});
            void api.getTaskTeam(selectedTaskId).then((t) => !cancelled && setTeamMembers(t.members)).catch(() => {});
            void api.listArtifacts(selectedTaskId).then((a) => !cancelled && setArtifacts(a.artifacts)).catch(() => {});
            void api.listTasks({ limit: 100 }).then((r) => !cancelled && setTasks(r.tasks)).catch(() => {});
          }
        },
      });
    };

    void boot();
    return () => {
      cancelled = true;
      currentTask.current = null;
      window.clearTimeout(timer);
      unsub?.();
    };
  }, [page, selectedTaskId, refreshTaskDetail, retry]);

  // Global keyboard shortcuts (Ctrl+K search, C/A/G task tabs, Esc close modals)
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (settings || e.isComposing) return;
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setShowSearch((v) => !v);
        return;
      }
      if (e.key === "Escape") {
        setMobileNavOpen(false);
        setShowCreate(false);
        setShowSearch(false);
        setShowAuth(false);
        setFilePreview(null);
        return;
      }
      const target = e.target as HTMLElement | null;
      if (
        page !== "tasks" ||
        !selectedTaskId ||
        showCreate ||
        showSearch ||
        showAuth ||
        filePreview ||
        e.ctrlKey ||
        e.metaKey ||
        e.altKey ||
        target?.matches("input, textarea, select")
      ) {
        return;
      }
      const k = e.key.toLowerCase();
      if (k === "c") setTaskTab("chat");
      if (k === "a") setTaskTab("activity");
      if (k === "g") setTaskTab("graph");
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [page, selectedTaskId, showCreate, showSearch, showAuth, filePreview, settings]);

  const navigate = (next: PageId, id?: string) => {
    if (page !== next || id !== selectedTaskId) window.scrollTo(0, 0);
    setPage(next);
    setSelectedTaskId(id ?? null);
    setTaskTab("chat");
    if (id !== selectedTaskId) {
      setSnapshot(null);
      setSseState(null);
      setLoadFailed(false);
    }
    if (next === "new") document.querySelector<HTMLTextAreaElement>(".new-chat textarea")?.focus();
  };

  const openTask = (taskId: string) => {
    navigate("tasks", taskId);
  };

  const startAutomation = (fromChat = false) => {
    const source = fromChat ? snapshot?.task : undefined;
    const followups = events.filter(e => e.type === "chat.user_message" && !e.payload.initial)
      .map(e => String(e.payload.text ?? "")).filter(Boolean);
    const reply = [...events].reverse().find(e => e.type === "chat.assistant_message");
    setConversion(source ? {
      kind: "campaign", source_chat_id: source.task_id, workdir: source.workdir,
      task: goal?.objective || source.objective, provider: source.provider_alias,
      followups, reference: String(reply?.payload.text ?? ""),
      profile: (["security", "objective", "neutral"].includes(source.profile)
        ? source.profile as "security" | "objective" | "neutral"
        : undefined),
      sandbox: source.sandbox === "docker" ? "docker" : "local", airgap: source.airgap,
    } : null);
    setAutomate(true);
    setShowCreate(true);
  };

  const handleCreateTask = async (input: CreateTaskInput) => {
    const created = await api.createTask(input);
    if (input.kind === "run") setDraft({ task: "", workdir: "" });
    toast(`已启动任务 ${created.task_id}`);
    await refreshGlobal();
    openTask(created.task_id);
  };

  const handleQuickStartChat = async () => {
    const prompt = draft.task.trim();
    if (!prompt || quickStarting) return;
    setQuickStarting(true);
    try {
      // Resolve execution settings against the selected workspace on the server.
      // Only the advanced form should send explicit sandbox and tool overrides.
      const provider = draft.provider || defaultModel || undefined;
      await handleCreateTask({
        task: prompt,
        workdir: draft.workdir.trim() || ".",
        kind: "run",
        interaction_mode: "chat",
        title: prompt.slice(0, 36),
        provider,
      });
    } catch (err) {
      handleApiError(err);
    } finally {
      setQuickStarting(false);
    }
  };

  const handleSendMessage = async (message: string) => {
    if (!selectedTaskId) return false;
    try {
      const res = await api.sendMessage(selectedTaskId, message);
      if (res.mode === "queued_live") {
        if (!res.delivered_live) {
          toast("消息未送达，草稿已保留，请稍后重试");
          return false;
        }
        toast("消息已加入当前任务的队列");
      }
      void api.getTask(selectedTaskId).then((s) => {
        if (currentTask.current === selectedTaskId) setSnapshot(s);
      }).catch(() => {});
      void api.listTasks({ limit: 100 }).then((r) => setTasks(r.tasks)).catch(() => {});
      return true;
    } catch (err) {
      handleApiError(err);
      return false;
    }
  };

  const handleStopTask = async () => {
    if (!selectedTaskId) return false;
    try {
      const res = await api.stopTask(selectedTaskId, "user_requested");
      toast(res.acknowledged ? "任务已停止" : "已发送停止请求，等待执行器确认…");
      await refreshTaskDetail(selectedTaskId);
      await refreshGlobal();
      return true;
    } catch (err) {
      handleApiError(err);
      return false;
    }
  };

  const handleApproveGoal = async (proposalId: string, approve: boolean, note: string) => {
    if (!selectedTaskId) return false;
    try {
      await api.decideGoal(selectedTaskId, proposalId, approve, note);
      toast(approve ? "已批准目标修订" : "已拒绝提案并保留原目标");
      await refreshTaskDetail(selectedTaskId);
      await refreshGlobal();
      return true;
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) await refreshTaskDetail(selectedTaskId);
      handleApiError(err);
      return false;
    }
  };

  const handleReviseGoal = async (objective: string, note: string) => {
    if (!selectedTaskId) return false;
    try {
      await api.reviseGoal(selectedTaskId, objective, undefined, note);
      toast("目标修订已生效并同步任务状态");
      await refreshTaskDetail(selectedTaskId);
      await refreshGlobal();
      return true;
    } catch (err) {
      handleApiError(err);
      return false;
    }
  };

  const handleSteerMember = async (member: string, message: string) => {
    if (!selectedTaskId) return false;
    try {
      const res = await api.steerMember(selectedTaskId, member, message);
      toast(res.delivered_live ? `已实时纠偏 ${member}` : `已写入 ${member} 纠偏邮箱`);
      await refreshTaskDetail(selectedTaskId);
      return true;
    } catch (err) {
      handleApiError(err);
      return false;
    }
  };

  const handlePreviewFile = async (path: string, root: "workdir" | "session") => {
    if (!selectedTaskId) return;
    try {
      const res = await api.previewFile(selectedTaskId, path, root);
      if (currentTask.current === selectedTaskId) setFilePreview(res);
    } catch (err) {
      handleApiError(err);
    }
  };

  const handleUpdateConfig = async (key: string, value: unknown) => {
    try {
      await api.updateConfig(key, value);
      toast(`已更新配置 ${key}=${String(value)}`);
      await refreshGlobal();
    } catch (err) {
      handleApiError(err);
    }
  };

  const settingsWorkspace =
    page === "tasks" && selectedTaskId && snapshot?.task.task_id === selectedTaskId
      ? snapshot.task.workdir
      : page === "new"
        ? draft.workdir.trim()
        : "";

  return (
    <div className="shell">
      <Sidebar
        page={page}
        selectedTaskId={selectedTaskId}
        tasks={tasks}
        health={health}
        mobileOpen={mobileNavOpen}
        onCloseMobile={() => setMobileNavOpen(false)}
        onNavigate={navigate}
        onAutomation={() => startAutomation()}
        onSearch={() => setShowSearch(true)}
        onSettings={setSettings}
      />

      <div className="main-area">
        <TopBar
          page={page}
          taskTitle={page === "tasks" && snapshot ? snapshot.task.title || snapshot.task.task_id : undefined}
          sseState={page === "tasks" ? sseState : null}
          lastSeq={events.length > 0 ? events[events.length - 1].seq : snapshot?.last_seq}
          onOpenMobile={() => setMobileNavOpen(true)}
          onOpenSearch={() => setShowSearch(true)}
          onOpenCreate={() => navigate("new")}
          onRefresh={() => {
            void refreshGlobal();
            if (loadFailed) setRetry(n => n + 1);
            else if (page === "tasks" && selectedTaskId) void refreshTaskDetail(selectedTaskId);
          }}
        />

        <main className={page === "new" ? "start-page" : "page-body"}>
          {page === "new" && (
            <NewChat draft={draft} onChange={setDraft} models={models} defaultModel={defaultModel}
              starting={quickStarting}
              onStart={handleQuickStartChat}
              onSearch={() => setShowSearch(true)} onSettings={setSettings}
              onReview={() => {setAutomate(false); setConversion(null); setShowCreate(true);}} />
          )}

          {page === "automation" && (
            <OverviewPage automation fetchPage={api.listTasks}
              onSelectTask={openTask} onCreateTask={() => startAutomation()} />
          )}
          {page === "schedules" && (
            <SchedulesPage models={models.map(m => m.alias)} onSelectTask={openTask} onToast={toast} />
          )}
          {page === "tasks" ? (
            selectedTaskId && snapshot?.task.task_id === selectedTaskId ? (
              <TaskDetailPage
                key={selectedTaskId}
                snapshot={snapshot}
                tab={taskTab}
                events={events}
                draft={taskDrafts[selectedTaskId] ?? ""}
                setDraft={value => setTaskDrafts(prev => {
                  // A request can finish after the user switches tabs and starts another draft.
                  if (!value && prev[selectedTaskId] !== taskDrafts[selectedTaskId]) return prev;
                  return { ...prev, [selectedTaskId]: value };
                })}
                graph={graph}
                goal={goal}
                teamMembers={teamMembers}
                artifacts={artifacts}
                onSwitchTab={setTaskTab}
                onControl={async action => {
                  try {
                    await api.controlAutomation(selectedTaskId, action);
                    toast(action === "pause" ? "已请求暂停，正在保存进度" : "已重新排队，沿用原预算");
                    await refreshTaskDetail(selectedTaskId);
                    await refreshGlobal();
                  } catch (err) { handleApiError(err); }
                }}
                onConvert={() => startAutomation(true)}
                onAccept={async () => {
                  try {
                    await api.acceptDelivery(selectedTaskId);
                    await refreshTaskDetail(selectedTaskId);
                    await refreshGlobal();
                  } catch (err) { handleApiError(err); }
                }}
                onSendMessage={handleSendMessage}
                onStopTask={handleStopTask}
                onApproveGoal={handleApproveGoal}
                onReviseGoal={handleReviseGoal}
                onSteerMember={handleSteerMember}
                onRefreshGraph={async () => {
                  const g = await api.getTaskGraph(selectedTaskId);
                  if (currentTask.current !== selectedTaskId) return;
                  setGraph(g);
                  toast("已刷新探索双图");
                }}
                onPreviewFile={handlePreviewFile}
                onToast={toast}
              />
            ) : selectedTaskId ? (
              loadFailed ? <button className="btn-edge" onClick={() => setRetry(n => n + 1)}>加载失败，重试</button>
                : <span role="status">加载会话中…</span>
            ) : (
              <OverviewPage
                fetchPage={api.listTasks}
                onSelectTask={openTask}
                onCreateTask={() => navigate("new")}
              />
            )
          ) : null}

          {page === "usage" ? (
            <UsageDoctorPage
              tasks={tasks}
              doctor={doctor}
              onRefreshDoctor={async (ws) => {
                const d = await api.doctor(ws);
                setDoctor(d);
              }}
              onGrantTrust={async (ws, note, scopes) => {
                await api.grantTrust(ws, note, scopes);
                toast("已授予工作区信任");
                await refreshGlobal();
              }}
              onRevokeTrust={async (ws) => {
                await api.revokeTrust(ws);
                toast("已撤销工作区信任");
                await refreshGlobal();
              }}
              onSelectTask={openTask}
            />
          ) : null}

          {settings ? (
            <SettingsPage
              initialSection={settings}
              onClose={() => setSettings(null)}
              workspace={settingsWorkspace}
              doctor={doctor}
              toast={toastMsg}
              prefs={prefs}
              onChangePrefs={(patch) => setPrefs((p) => ({ ...p, ...patch }))}
              models={models}
              defaultModel={defaultModel}
              config={config}
              onModelsChanged={async message => { await refreshGlobal(); toast(message); }}
              onUpdateConfig={handleUpdateConfig}
              onOpenAuth={() => { setSettings(null); setShowAuth(true); }}
              onToast={toast}
            />
          ) : null}
        </main>
      </div>

      {showCreate ? (
        <CreateTaskModal
          automation={automate}
          initial={conversion ?? { ...draft, task: automate ? "" : draft.task, workdir: draft.workdir.trim() || ".",
            sandbox: config?.values.sandbox === "docker" ? "docker" : "local", airgap: !!config?.values.airgap }}
          models={models}
          defaultModel={defaultModel}
          defaultProfile={(["security", "objective", "neutral"].includes(String(config?.values.profile || ""))
            ? String(config?.values.profile) as "security" | "objective" | "neutral"
            : "neutral")}
          onClose={() => setShowCreate(false)}
          onSubmit={handleCreateTask}
        />
      ) : null}

      {showSearch ? (
        <SearchModal
          tasks={tasks}
          onClose={() => setShowSearch(false)}
          onSelect={openTask}
        />
      ) : null}

      {filePreview ? (
        <FilePreviewModal preview={filePreview} onClose={() => setFilePreview(null)} />
      ) : null}

      {showAuth ? (
        <AuthModal
          initialToken={getStoredToken()}
          onClose={() => setShowAuth(false)}
          onSave={(tok) => {
            setStoredToken(tok);
            toast(tok ? "已保存访问令牌，正在重连…" : "已清除访问令牌");
            void refreshGlobal();
          }}
        />
      ) : null}

      {toastMsg && !settings ? <div className="toast">{toastMsg}</div> : null}
    </div>
  );
}
