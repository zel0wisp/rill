import type {
  AddModelInput,
  BudgetEntry,
  BudgetResponse,
  BudgetSettings,
  CreateTaskInput,
  DoctorResponse,
  DualGraphDTO,
  ExtensionsListResponse,
  FilePreviewResponse,
  GoalDocument,
  GoalSummary,
  HealthResponse,
  ModelsListResponse,
  PluginInfoPublic,
  ProviderCheck,
  ResolvedConfigResponse,
  RillEvent,
  SkillInfoPublic,
  TaskArtifact,
  TaskListQuery,
  TaskListResponse,
  TaskSnapshot,
  TeamMember,
  WorkerAutostartResponse,
  WorkerConfig,
  WorkerStatus,
  ScheduleDetail,
  ScheduleInput,
  ScheduleRun,
} from "./types";

const TOKEN_KEY = "rill_workbench_token";

export function getStoredToken(): string {
  try {
    return localStorage.getItem(TOKEN_KEY) || "";
  } catch {
    return "";
  }
}

export function setStoredToken(token: string): void {
  try {
    if (token.trim()) {
      localStorage.setItem(TOKEN_KEY, token.trim());
    } else {
      localStorage.removeItem(TOKEN_KEY);
    }
  } catch {
    // ignore storage errors
  }
}

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const token = getStoredToken();
  const headers = new Headers(init.headers || {});
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }
  if (init.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const resp = await fetch(path, { ...init, headers });
  const text = await resp.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = text;
    }
  }
  if (!resp.ok) {
    const detail =
      parsed && typeof parsed === "object" && "detail" in parsed
        ? String((parsed as { detail: unknown }).detail)
        : typeof parsed === "string" && parsed.trim()
          ? parsed
          : `HTTP ${resp.status}`;
    throw new ApiError(resp.status, detail);
  }
  return parsed as T;
}

export const api = {
  health: () => request<HealthResponse>("/api/v1/health"),

  doctor: (workspace?: string) => {
    const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
    return request<DoctorResponse>(`/api/v1/doctor${qs}`);
  },

  config: (workspace?: string) => {
    const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
    return request<ResolvedConfigResponse>(`/api/v1/config${qs}`);
  },

  updateConfig: (key: string, value: unknown, workspace?: string) => {
    const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
    return request<{ ok: boolean; key: string; value: unknown }>(`/api/v1/config/${encodeURIComponent(key)}${qs}`, {
      method: "PUT",
      body: JSON.stringify({ value }),
    });
  },

  grantTrust: (workspace: string, note = "", scopes?: string[]) =>
    request<{ ok: boolean }>("/api/v1/trust", {
      method: "POST",
      body: JSON.stringify({ workspace, note, ...(scopes ? { scopes } : {}) }),
    }),

  revokeTrust: (workspace: string, scope?: string) =>
    request<{ ok: boolean; revoked: boolean; remaining_scopes?: string[] }>(
      `/api/v1/trust?workspace=${encodeURIComponent(workspace)}${scope ? `&scope=${encodeURIComponent(scope)}` : ""}`, {
      method: "DELETE",
    }),

  listTrust: (workspace?: string) =>
    request<{ workspace?: string; scopes?: string[]; workspaces?: { workspace: string; scopes: string[]; note?: string }[] }>(
      `/api/v1/trust${workspace ? `?workspace=${encodeURIComponent(workspace)}` : ""}`,
    ),

  grantExtensionTrust: (workspace: string, scopes: string[], note = "") =>
    request<{ ok: boolean; trusted: { workspace: string; scopes: string[] } }>("/api/v1/extensions/trust", {
      method: "POST",
      body: JSON.stringify({ workspace, scopes, note }),
    }),

  revokeExtensionTrust: (workspace: string, scope: string) =>
    request<{ ok: boolean; revoked: boolean; scopes: string[] }>(
      `/api/v1/extensions/trust?workspace=${encodeURIComponent(workspace)}&scope=${encodeURIComponent(scope)}`,
      { method: "DELETE" },
    ),

  listModels: (workspace?: string) => {
    const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
    return request<ModelsListResponse>(`/api/v1/models${qs}`);
  },

  addModel: (payload: AddModelInput, workspace?: string) => {
    const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
    return request<{ ok: boolean }>(`/api/v1/models${qs}`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  editModel: (alias: string, payload: AddModelInput) =>
    request<{ ok: boolean }>("/api/v1/models/" + encodeURIComponent(alias), {
      method: "PUT", body: JSON.stringify(payload),
    }),

  discoverModels: (payload: ProviderCheck, signal: AbortSignal) =>
    request<{ models: string[]; latency_ms: number; has_more: boolean }>("/api/v1/models/discover", {
      method: "POST", body: JSON.stringify(payload), signal,
    }),

  testModel: (payload: ProviderCheck & { model: string }, signal: AbortSignal) =>
    request<{ latency_ms: number }>("/api/v1/models/test", {
      method: "POST", body: JSON.stringify(payload), signal,
    }),

  removeModel: (alias: string, workspace?: string) => {
    const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
    return request<{ ok: boolean; removed: string }>(`/api/v1/models/${encodeURIComponent(alias)}${qs}`, {
      method: "DELETE",
    });
  },

  setDefaultModel: (alias: string, workspace?: string) => {
    const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
    return request<{ ok: boolean; default: string }>(`/api/v1/models/${encodeURIComponent(alias)}/default${qs}`, {
      method: "POST",
    });
  },

  listTasks: (query: TaskListQuery = {}) => {
    const params = new URLSearchParams({
      limit: String(query.limit ?? 100),
      offset: String(query.offset ?? 0),
    });
    if (query.status) params.set("status", query.status);
    if (query.group && query.group !== "all") params.set("group", query.group);
    if (query.kind) params.set("kind", query.kind);
    if (query.interaction_mode) params.set("interaction_mode", query.interaction_mode);
    if (query.q && query.q.trim()) params.set("q", query.q.trim());
    return request<TaskListResponse>(`/api/v1/tasks?${params.toString()}`);
  },

  // ---- Resident worker ----------------------------------------------------
  workerStatus: () => request<WorkerStatus>("/api/v1/worker/status"),

  workerStart: (dryRun = false) =>
    request<{ ok: boolean; started?: boolean; pid?: number; already_running?: boolean; status?: WorkerStatus }>(
      `/api/v1/worker/start${dryRun ? "?dry_run=true" : ""}`,
      { method: "POST" },
    ),

  workerStop: (payload: { force?: boolean; timeout_s?: number } = {}) =>
    request<{ ok: boolean; stopped: boolean; forced?: boolean; reason?: string; status?: WorkerStatus }>(
      "/api/v1/worker/stop",
      { method: "POST", body: JSON.stringify(payload) },
    ),

  workerRestart: (payload: { force?: boolean; timeout_s?: number } = {}) =>
    request<{ ok: boolean }>("/api/v1/worker/restart", { method: "POST", body: JSON.stringify(payload) }),

  workerLogs: (lines = 200) =>
    request<{ path: string; lines: string[] }>(`/api/v1/worker/logs?lines=${lines}`),

  workerConfig: () => request<{ config: WorkerConfig; path: string }>("/api/v1/worker/config"),

  updateWorkerConfig: (patch: { worker?: Record<string, unknown>; recovery?: Record<string, unknown>; budget?: Record<string, unknown> }) =>
    request<{ ok: boolean; config: WorkerConfig; restart_required: boolean }>("/api/v1/worker/config", {
      method: "PUT",
      body: JSON.stringify(patch),
    }),

  workerAutostart: () => request<WorkerAutostartResponse>("/api/v1/worker/autostart"),

  enableAutostart: (dryRun = false) =>
    request<{ ok: boolean; [key: string]: unknown }>("/api/v1/worker/autostart/enable", {
      method: "POST",
      body: JSON.stringify({ dry_run: dryRun }),
    }),

  disableAutostart: (dryRun = false) =>
    request<{ ok: boolean; [key: string]: unknown }>("/api/v1/worker/autostart/disable", {
      method: "POST",
      body: JSON.stringify({ dry_run: dryRun }),
    }),

  // ---- Global budget ------------------------------------------------------
  budget: () => request<BudgetResponse>("/api/v1/budget"),

  updateBudget: (patch: Partial<BudgetSettings>) =>
    request<{ ok: boolean; summary: BudgetResponse["summary"]; settings: BudgetSettings }>("/api/v1/budget", {
      method: "PUT",
      body: JSON.stringify(patch),
    }),

  budgetEntries: (limit = 200, day?: string) => {
    const params = new URLSearchParams({ limit: String(limit) });
    if (day) params.set("day", day);
    return request<{ entries: BudgetEntry[]; summary: BudgetResponse["summary"] }>(
      `/api/v1/budget/entries?${params.toString()}`,
    );
  },

  // ---- Scheduled tasks ----------------------------------------------------
  listSchedules: () => request<{ count: number; schedules: ScheduleDetail[] }>("/api/v1/schedules"),

  createSchedule: (payload: ScheduleInput) =>
    request<ScheduleDetail>("/api/v1/schedules", { method: "POST", body: JSON.stringify(payload) }),

  getSchedule: (id: string) => request<ScheduleDetail>(`/api/v1/schedules/${encodeURIComponent(id)}`),

  updateSchedule: (id: string, patch: Partial<ScheduleInput>) =>
    request<ScheduleDetail>(`/api/v1/schedules/${encodeURIComponent(id)}`, {
      method: "PUT",
      body: JSON.stringify(patch),
    }),

  deleteSchedule: (id: string) =>
    request<{ ok: boolean; removed: string }>(`/api/v1/schedules/${encodeURIComponent(id)}`, { method: "DELETE" }),

  setScheduleEnabled: (id: string, enabled: boolean) =>
    request<ScheduleDetail>(`/api/v1/schedules/${encodeURIComponent(id)}/${enabled ? "enable" : "disable"}`, {
      method: "POST",
    }),

  runSchedule: (id: string, force = false) =>
    request<ScheduleRun>(`/api/v1/schedules/${encodeURIComponent(id)}/run${force ? "?force=true" : ""}`, {
      method: "POST",
    }),

  scheduleRuns: (id: string) =>
    request<{ schedule_id: string; runs_count: number; runs: ScheduleRun[] }>(
      `/api/v1/schedules/${encodeURIComponent(id)}/runs`,
    ),

  createTask: (payload: CreateTaskInput) =>
    request<{ task_id: string; status: string; session_dir: string }>("/api/v1/tasks", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  getTask: (taskId: string) => request<TaskSnapshot>(`/api/v1/tasks/${encodeURIComponent(taskId)}`),

  getTaskEvents: (taskId: string, afterSeq = 0) =>
    request<{ task_id: string; count: number; last_seq: number; events: RillEvent[] }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/events?after_seq=${afterSeq}`,
    ),

  getTaskGraph: (taskId: string) => request<DualGraphDTO>(`/api/v1/tasks/${encodeURIComponent(taskId)}/graph`),

  getTaskGoal: (taskId: string) =>
    request<{ task_id: string; goal: GoalDocument; summary: GoalSummary }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/goal`,
    ),

  decideGoal: (taskId: string, proposalId: string, approve: boolean, note = "") =>
    request<{ ok: boolean; task_status: string; objective: string; goal: GoalDocument }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/goal/decision`,
      {
        method: "POST",
        body: JSON.stringify({ proposal_id: proposalId, approve, note }),
      },
    ),

  reviseGoal: (taskId: string, objective?: string, scope?: string[], note = "") =>
    request<{ ok: boolean; task_status: string; objective: string; goal: GoalDocument }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/goal/revise`,
      {
        method: "POST",
        body: JSON.stringify({
          ...(objective !== undefined ? { objective } : {}),
          ...(scope !== undefined ? { scope } : {}),
          note,
        }),
      },
    ),

  getTaskTeam: (taskId: string) =>
    request<{ task_id: string; members: TeamMember[]; team_state: Record<string, unknown> | null }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/team`,
    ),

  steerMember: (taskId: string, member: string, message: string) =>
    request<{ ok: boolean; name: string; delivered_live: boolean }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/steer`,
      {
        method: "POST",
        body: JSON.stringify({ member, message }),
      },
    ),

  controlAutomation: (id: string, action: "pause" | "resume") =>
    request<{status: string}>("/api/v1/tasks/" + encodeURIComponent(id) + "/" + action, {method: "POST"}),

  acceptDelivery: (id: string) =>
    request<{status: string}>("/api/v1/tasks/" + encodeURIComponent(id) + "/accept", {method: "POST"}),

  sendMessage: (taskId: string, message: string) =>
    request<{
      ok: boolean;
      task_id: string;
      mode: "queued_live" | "followup_started";
      delivered_live: boolean;
      status: string;
    }>(`/api/v1/tasks/${encodeURIComponent(taskId)}/messages`, {
      method: "POST",
      body: JSON.stringify({ message }),
    }),

  stopTask: (taskId: string, reason = "user_requested") =>
    request<{
      ok: boolean;
      task_id: string;
      status: string;
      stop_requested: boolean;
      live_cancelled: boolean;
      acknowledged: boolean;
    }>(`/api/v1/tasks/${encodeURIComponent(taskId)}/stop`, {
      method: "POST",
      body: JSON.stringify({ reason }),
    }),

  listArtifacts: (taskId: string) =>
    request<{ task_id: string; session_dir: string; artifacts: TaskArtifact[] }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/artifacts`,
    ),

  previewFile: (taskId: string, path: string, root: "workdir" | "session" = "workdir") => {
    const params = new URLSearchParams({ path, root });
    return request<FilePreviewResponse>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/file?${params.toString()}`,
    );
  },

  listExtensions: (workspace?: string) => {
    const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
    return request<ExtensionsListResponse>(`/api/v1/extensions${qs}`);
  },

  toggleSkill: (name: string, enabled: boolean, workspace?: string) => {
    const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
    return request<{ ok: boolean; skill: SkillInfoPublic }>(
      `/api/v1/extensions/skills/${encodeURIComponent(name)}/toggle${qs}`,
      { method: "POST", body: JSON.stringify({ enabled }) },
    );
  },

  installSkill: (sourcePath: string, overwrite = false, workspace?: string) => {
    const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
    return request<{ ok: boolean; skill: SkillInfoPublic }>(`/api/v1/extensions/skills/install${qs}`, {
      method: "POST",
      body: JSON.stringify({ source_path: sourcePath, overwrite }),
    });
  },

  removeSkill: (name: string, workspace?: string) => {
    const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
    return request<{ ok: boolean; removed: string }>(`/api/v1/extensions/skills/${encodeURIComponent(name)}${qs}`, {
      method: "DELETE",
    });
  },

  togglePlugin: (name: string, enabled: boolean, workspace?: string) => {
    const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
    return request<{ ok: boolean; plugin: PluginInfoPublic }>(
      `/api/v1/extensions/plugins/${encodeURIComponent(name)}/toggle${qs}`,
      { method: "POST", body: JSON.stringify({ enabled }) },
    );
  },

  installPlugin: (sourcePath: string, overwrite = false, workspace?: string) => {
    const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
    return request<{ ok: boolean; plugin: PluginInfoPublic }>(`/api/v1/extensions/plugins/install${qs}`, {
      method: "POST",
      body: JSON.stringify({ source_path: sourcePath, overwrite }),
    });
  },

  removePlugin: (name: string, workspace?: string) => {
    const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
    return request<{ ok: boolean; removed: string }>(`/api/v1/extensions/plugins/${encodeURIComponent(name)}${qs}`, {
      method: "DELETE",
    });
  },
};

export type SseConnectionState = "connecting" | "live" | "reconnecting" | "closed";

/**
 * Resilient SSE subscriber backed by `GET /api/v1/tasks/{taskId}/stream`.
 * Tracks the highest seen `seq` so browser reconnects never duplicate or drop events.
 */
export function subscribeTaskStream(
  taskId: string,
  options: {
    afterSeq?: number;
    onEvent: (ev: RillEvent) => void;
    onStateChange?: (state: SseConnectionState) => void;
  },
): () => void {
  let closed = false;
  let cursor = Math.max(0, options.afterSeq || 0);
  let es: EventSource | null = null;
  let retryTimer: number | null = null;

  const knownEvents = [
    "task.created",
    "task.status_changed",
    "task.stop_requested",
    "task.completed",
    "task.failed",
    "task.stopped",
    "turn.started",
    "turn.finished",
    "tool.called",
    "tool.finished",
    "wave.started",
    "wave.finished",
    "goal.initialized",
    "goal.revised",
    "goal.criterion_proved",
    "goal.criterion_failed",
    "goal.proposal_submitted",
    "goal.proposal_decided",
    "goal.blocked",
    "team.spawned",
    "team.member_finished",
    "team.steered",
    "team.stopped",
    "budget.settled",
    "verifier.checked",
    "stuck.detected",
    "settlement.started",
    "settlement.finished",
    "memory.recorded",
    "memory.superseded",
    "evidence.recorded",
    "graph.updated",
    "chat.user_message",
    "chat.assistant_delta",
    "chat.assistant_message",
  ];

  const handleMessage = (raw: MessageEvent) => {
    if (!raw.data) return;
    try {
      const ev = JSON.parse(raw.data) as RillEvent;
      if (typeof ev.seq === "number" && ev.seq > cursor) {
        cursor = ev.seq;
        options.onEvent(ev);
      }
    } catch {
      // ignore malformed frames
    }
  };

  const connect = () => {
    if (closed) return;
    options.onStateChange?.(cursor > 0 ? "reconnecting" : "connecting");
    const params = new URLSearchParams({ after_seq: String(cursor), follow: "true" });
    const token = getStoredToken();
    if (token) params.set("token", token);
    const url = `/api/v1/tasks/${encodeURIComponent(taskId)}/stream?${params.toString()}`;
    es = new EventSource(url);

    es.onopen = () => {
      if (!closed) options.onStateChange?.("live");
    };
    es.onmessage = handleMessage;
    for (const evType of knownEvents) {
      es.addEventListener(evType, handleMessage);
    }
    es.onerror = () => {
      if (closed) return;
      es?.close();
      es = null;
      options.onStateChange?.("reconnecting");
      retryTimer = window.setTimeout(connect, 2000);
    };
  };

  connect();

  return () => {
    closed = true;
    if (retryTimer !== null) window.clearTimeout(retryTimer);
    es?.close();
    es = null;
    options.onStateChange?.("closed");
  };
}
