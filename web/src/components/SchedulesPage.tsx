import { useCallback, useEffect, useState } from "react";
import {
  CalendarClock,
  ChevronDown,
  ChevronRight,
  Pause,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Trash2,
  X,
} from "lucide-react";
import { api, ApiError } from "../api";
import type { ScheduleDetail, ScheduleInput, ScheduleRun } from "../types";
import { formatCost, formatDateTime } from "../utils";

interface SchedulesPageProps {
  models: string[];
  onSelectTask: (taskId: string) => void;
  onToast: (message: string) => void;
}

const KIND_LABELS: Record<string, string> = {
  once: "单次",
  interval: "固定间隔",
  daily: "每日",
  weekly: "每周",
  cron: "Cron",
};

const RUN_STATUS_LABELS: Record<string, string> = {
  pending: "排队中",
  queued: "排队中",
  running: "运行中",
  launched: "已启动",
  fired: "已启动",
  skipped_overlap: "跳过（上次未完成）",
  skipped_budget: "跳过（预算不足）",
  missed: "已错过（跳过）",
  failed: "创建失败",
  completed: "已完成",
  stopped: "已停止",
};

const WEEKDAY_OPTIONS = [
  ["mon", "周一"],
  ["tue", "周二"],
  ["wed", "周三"],
  ["thu", "周四"],
  ["fri", "周五"],
  ["sat", "周六"],
  ["sun", "周日"],
] as const;

interface FormState {
  title: string;
  task: string;
  workdir: string;
  kind: ScheduleDetail["kind"];
  at: string;
  every: string;
  time: string;
  weekdays: string[];
  cron: string;
  timezone: string;
  misfire_policy: "skip" | "run_once";
  per_run_cost_usd: string;
  total_budget_usd: string;
  provider: string;
  acceptance: "human_review" | "file_nonempty" | "json_valid";
  deliverable: string;
}

const EMPTY_FORM: FormState = {
  title: "",
  task: "",
  workdir: ".",
  kind: "daily",
  at: "",
  every: "30m",
  time: "09:00",
  weekdays: ["mon"],
  cron: "0 9 * * 1-5",
  timezone: "UTC",
  misfire_policy: "skip",
  per_run_cost_usd: "0",
  total_budget_usd: "",
  provider: "",
  acceptance: "human_review",
  deliverable: "",
};

// datetime-local needs the schedule's wall clock, regardless of the browser's zone.
function scheduleTime(epoch: number, timezone: string): string {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: timezone, year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).formatToParts(new Date(epoch * 1000));
  const v = Object.fromEntries(parts.map(({ type, value }) => [type, value]));
  return `${v.year}-${v.month}-${v.day}T${v.hour}:${v.minute}`;
}

function formFromSchedule(s: ScheduleDetail): FormState {
  const weekdays = (s.weekdays || []).map((n) => ["mon", "tue", "wed", "thu", "fri", "sat", "sun"][n] || "mon");
  return {
    title: s.title || "",
    task: s.task || "",
    workdir: s.workdir || ".",
    kind: s.kind,
    at: s.at != null ? scheduleTime(s.at, s.timezone) : "",
    every: s.every_s ? `${s.every_s}s` : "30m",
    time: s.time || "09:00",
    weekdays: weekdays.length ? weekdays : ["mon"],
    cron: s.cron || "0 9 * * 1-5",
    timezone: s.timezone || "UTC",
    misfire_policy: (s.misfire_policy as "skip" | "run_once") || "skip",
    per_run_cost_usd: String(s.per_run_cost_usd ?? 0),
    total_budget_usd: s.total_budget_usd === null || s.total_budget_usd === undefined ? "" : String(s.total_budget_usd),
    provider: String(s.provider || ""),
    acceptance: (s.acceptance as FormState["acceptance"]) || "human_review",
    deliverable: String(s.deliverable || ""),
  };
}

function formToPayload(f: FormState): ScheduleInput {
  const payload: ScheduleInput = {
    title: f.title.trim() || undefined,
    task: f.task.trim(),
    workdir: f.workdir.trim(),
    kind: f.kind,
    timezone: f.timezone.trim(),
    misfire_policy: f.misfire_policy,
    per_run_cost_usd: Number(f.per_run_cost_usd),
    total_budget_usd: f.total_budget_usd.trim() === "" ? null : Number(f.total_budget_usd),
    provider: f.provider.trim() || undefined,
    acceptance: f.acceptance,
    deliverable: f.acceptance === "human_review" ? null : f.deliverable.trim() || null,
  };
  if (f.kind === "once") payload.at = f.at.trim();
  if (f.kind === "interval") payload.every_s = f.every.trim();
  if (f.kind === "daily" || f.kind === "weekly") payload.time = f.time.trim();
  if (f.kind === "weekly") payload.weekdays = f.weekdays;
  if (f.kind === "cron") payload.cron = f.cron.trim();
  return payload;
}

function describeTrigger(s: ScheduleDetail): string {
  switch (s.kind) {
    case "once":
      return `单次 · ${s.at != null ? scheduleTime(s.at, s.timezone).replace("T", " ") : "-"}`;
    case "interval":
      return `每 ${s.every_s ?? "?"} 秒`;
    case "daily":
      return `每日 ${s.time || "-"}`;
    case "weekly": {
      const names = ["一", "二", "三", "四", "五", "六", "日"];
      const days = (s.weekdays || []).map((n) => names[n] ?? String(n)).join("、");
      return `每周 ${days} ${s.time || "-"}`;
    }
    case "cron":
      return `Cron ${s.cron || "-"}`;
    default:
      return s.kind;
  }
}

function errText(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  return err instanceof Error ? err.message : String(err);
}

export function SchedulesPage({ models, onSelectTask, onToast }: SchedulesPageProps) {
  const [schedules, setSchedules] = useState<ScheduleDetail[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [busyId, setBusyId] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [editing, setEditing] = useState<string | "new" | null>(null);
  const [form, setForm] = useState<FormState>(EMPTY_FORM);
  const [formError, setFormError] = useState("");
  const [saving, setSaving] = useState(false);
  const [runs, setRuns] = useState<Record<string, ScheduleRun[]>>({});

  const load = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const res = await api.listSchedules();
      setSchedules(res.schedules);
      setError("");
    } catch (err) {
      setError(errText(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const toggleExpand = async (id: string) => {
    const next = !expanded[id];
    setExpanded((prev) => ({ ...prev, [id]: next }));
    if (next) {
      try {
        const res = await api.scheduleRuns(id);
        setRuns((prev) => ({ ...prev, [id]: res.runs }));
      } catch (err) {
        onToast(`加载执行历史失败：${errText(err)}`);
      }
    }
  };

  const openCreate = () => {
    setEditing("new");
    setForm({ ...EMPTY_FORM, workdir: "." });
    setFormError("");
  };

  const openEdit = (s: ScheduleDetail) => {
    setEditing(s.schedule_id);
    setForm(formFromSchedule(s));
    setFormError("");
  };

  const submitForm = async () => {
    if (!form.task.trim()) {
      setFormError("请填写任务目标。");
      return;
    }
    if (!Number.isFinite(Number(form.per_run_cost_usd)) || Number(form.per_run_cost_usd) < 0) {
      setFormError("单次预算必须是非负数字（0 表示仅免费模型）。");
      return;
    }
    setSaving(true);
    try {
      const payload = formToPayload(form);
      if (editing === "new") {
        await api.createSchedule(payload);
        onToast("已创建定时任务");
      } else if (editing) {
        // Only send fields relevant to the current trigger kind; the backend keeps
        // already-created task instances unchanged.
        const saved = schedules.find((s) => s.schedule_id === editing);
        if (saved?.kind === "once" && saved.at != null && form.kind === "once" &&
            saved.timezone === payload.timezone && form.at === scheduleTime(saved.at, saved.timezone)) {
          // Keep seconds and the original DST fold when only editing other fields.
          delete payload.at;
        }
        await api.updateSchedule(editing, payload);
        onToast("已更新定时任务（仅影响之后的触发）");
      }
      setEditing(null);
      await load();
    } catch (err) {
      setFormError(errText(err));
    } finally {
      setSaving(false);
    }
  };

  const act = async (id: string, fn: () => Promise<unknown>, okMessage: string) => {
    setBusyId(id);
    try {
      await fn();
      onToast(okMessage);
      await load(true);
      if (expanded[id]) {
        const res = await api.scheduleRuns(id);
        setRuns((prev) => ({ ...prev, [id]: res.runs }));
      }
    } catch (err) {
      onToast(errText(err));
    } finally {
      setBusyId(null);
    }
  };

  const remove = (s: ScheduleDetail) => {
    if (!window.confirm(`删除定时任务「${s.title || s.schedule_id}」？已创建的任务实例不会被删除。`)) return;
    void act(s.schedule_id, () => api.deleteSchedule(s.schedule_id), "已删除定时任务");
  };

  return (
    <div>
      <div className="spread wrap" style={{ marginBottom: 10 }}>
        <div className="row wrap">
          <h2><CalendarClock size={18} style={{ verticalAlign: "-3px", marginRight: 6 }} />定时任务</h2>
          <small className="muted">由常驻后台 Worker 调度；每次触发创建一个独立任务实例。</small>
        </div>
        <div className="row wrap">
          <button className="btn-edge" onClick={() => void load()} disabled={loading}>
            <RefreshCw size={14} />刷新
          </button>
          <button className="btn-primary" onClick={openCreate}><Plus size={15} />新建定时任务</button>
        </div>
      </div>

      {error ? <div className="box" role="alert" style={{ marginBottom: 10 }}>加载失败：{error}</div> : null}

      {editing ? (
        <div className="box" style={{ marginBottom: 14, display: "flex", flexDirection: "column", gap: 12 }}>
          <div className="spread">
            <h2>{editing === "new" ? "新建定时任务" : `编辑定时任务 ${editing}`}</h2>
            <button className="btn-icon" aria-label="关闭编辑" onClick={() => setEditing(null)}><X size={16} /></button>
          </div>
          <div className="form-grid">
            <label className="field-label">名称（可选）
              <input className="field-input" value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} />
            </label>
            <label className="field-label">工作区目录
              <input className="field-input" value={form.workdir} onChange={(e) => setForm({ ...form, workdir: e.target.value })} />
            </label>
            <label className="field-label" style={{ gridColumn: "1 / -1" }}>任务目标
              <textarea className="field-textarea" rows={3} value={form.task}
                onChange={(e) => setForm({ ...form, task: e.target.value })} />
            </label>
            <label className="field-label">触发方式
              <select className="field-select" value={form.kind}
                onChange={(e) => setForm({ ...form, kind: e.target.value as FormState["kind"] })}>
                {Object.entries(KIND_LABELS).map(([id, label]) => (
                  <option key={id} value={id}>{label}</option>
                ))}
              </select>
            </label>
            <label className="field-label">时区（IANA）
              <input className="field-input" value={form.timezone} placeholder="Asia/Shanghai"
                onChange={(e) => setForm({ ...form, timezone: e.target.value })} />
            </label>
            {form.kind === "once" && (
              <label className="field-label">执行时间（本地时间）
                <input className="field-input" type="datetime-local" value={form.at}
                  onChange={(e) => setForm({ ...form, at: e.target.value })} />
              </label>
            )}
            {form.kind === "interval" && (
              <label className="field-label">间隔（如 30m / 2h / 1d / 90s）
                <input className="field-input" value={form.every}
                  onChange={(e) => setForm({ ...form, every: e.target.value })} />
              </label>
            )}
            {(form.kind === "daily" || form.kind === "weekly") && (
              <label className="field-label">时间（HH:MM）
                <input className="field-input" type="time" value={form.time}
                  onChange={(e) => setForm({ ...form, time: e.target.value })} />
              </label>
            )}
            {form.kind === "weekly" && (
              <div className="field-label" style={{ gridColumn: "1 / -1" }}>星期
                <div className="row wrap">
                  {WEEKDAY_OPTIONS.map(([id, label]) => (
                    <label key={id} className="row" style={{ gap: 4 }}>
                      <input type="checkbox" checked={form.weekdays.includes(id)}
                        onChange={(e) => setForm({
                          ...form,
                          weekdays: e.target.checked
                            ? [...form.weekdays, id]
                            : form.weekdays.filter((w) => w !== id),
                        })} />
                      {label}
                    </label>
                  ))}
                </div>
              </div>
            )}
            {form.kind === "cron" && (
              <label className="field-label" style={{ gridColumn: "1 / -1" }}>Cron 表达式（分 时 日 月 周）
                <input className="field-input mono" value={form.cron} onChange={(e) => setForm({ ...form, cron: e.target.value })} />
              </label>
            )}
            <label className="field-label">单次运行预算（USD，0 表示仅免费模型）
              <input className="field-input" type="number" min={0} step="0.01" value={form.per_run_cost_usd}
                onChange={(e) => setForm({ ...form, per_run_cost_usd: e.target.value })} />
            </label>
            <label className="field-label">累计预算上限（USD，留空不限）
              <input className="field-input" type="number" min={0} step="0.01" value={form.total_budget_usd}
                onChange={(e) => setForm({ ...form, total_budget_usd: e.target.value })} />
            </label>
            <label className="field-label">错过执行策略
              <select className="field-select" value={form.misfire_policy}
                onChange={(e) => setForm({ ...form, misfire_policy: e.target.value as FormState["misfire_policy"] })}>
                <option value="skip">跳过（默认，仅记录）</option>
                <option value="run_once">只补跑最近一次</option>
              </select>
            </label>
            <label className="field-label">模型（留空用默认）
              <input className="field-input" list="sched-models" value={form.provider}
                onChange={(e) => setForm({ ...form, provider: e.target.value })} />
              <datalist id="sched-models">{models.map((m) => <option key={m} value={m} />)}</datalist>
            </label>
            <label className="field-label">验收方式
              <select className="field-select" value={form.acceptance}
                onChange={(e) => setForm({ ...form, acceptance: e.target.value as FormState["acceptance"] })}>
                <option value="human_review">由我验收</option>
                <option value="file_nonempty">文件非空</option>
                <option value="json_valid">有效 JSON</option>
              </select>
            </label>
            {form.acceptance !== "human_review" && (
              <label className="field-label">交付文件路径（相对工作区）
                <input className="field-input" value={form.deliverable}
                  onChange={(e) => setForm({ ...form, deliverable: e.target.value })} />
              </label>
            )}
          </div>
          {editing !== "new" ? <small className="muted">修改只影响之后的触发；已经创建的任务实例保持原请求不变。</small> : null}
          {formError ? <small role="alert" style={{ color: "var(--amber)" }}>{formError}</small> : null}
          <div className="row">
            <button className="btn-primary" disabled={saving} onClick={() => void submitForm()}>
              {saving ? "保存中…" : editing === "new" ? "创建" : "保存修改"}
            </button>
            <button className="btn-edge" onClick={() => setEditing(null)}>取消</button>
          </div>
        </div>
      ) : null}

      {loading && schedules.length === 0 ? (
        <div className="box" style={{ textAlign: "center", padding: 28 }}><span role="status">加载定时任务…</span></div>
      ) : schedules.length === 0 ? (
        <div className="box" style={{ textAlign: "center", padding: 36 }}>
          <p className="muted" style={{ marginBottom: 12 }}>还没有定时任务。创建后会由常驻 Worker 在计划时间自动启动独立任务。</p>
          <button className="btn-primary" onClick={openCreate}><Plus size={15} />新建定时任务</button>
        </div>
      ) : (
        schedules.map((s) => {
          const open = !!expanded[s.schedule_id];
          const runList = runs[s.schedule_id] ?? s.runs ?? [];
          const busy = busyId === s.schedule_id;
          return (
            <div key={s.schedule_id} className="box" style={{ marginBottom: 10 }}>
              <div className="spread wrap" style={{ gap: 8 }}>
                <div className="grow" style={{ minWidth: 220 }}>
                  <div className="row wrap">
                    <strong>{s.title || s.task.slice(0, 40)}</strong>
                    <span className="tag">{KIND_LABELS[s.kind] || s.kind}</span>
                    <span className={"tag " + (s.enabled ? "status-running" : "status-paused")}>
                      {s.enabled ? "已启用" : "已停用"}
                    </span>
                    <span className="mono muted" style={{ fontSize: 12 }}>{s.schedule_id}</span>
                  </div>
                  <small className="muted" style={{ display: "block" }}>{describeTrigger(s)} · {s.timezone} · 错过：{s.misfire_policy === "run_once" ? "补跑最近一次" : "跳过"}</small>
                  <small className="muted" style={{ display: "block", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                    目标：{s.task} · 工作区：{s.workdir}
                  </small>
                </div>
                <div className="row wrap">
                  <button className="btn-edge" disabled={busy} onClick={() => openEdit(s)}><Pencil size={14} />编辑</button>
                  <button className="btn-edge" disabled={busy}
                    onClick={() => void act(s.schedule_id, () => api.setScheduleEnabled(s.schedule_id, !s.enabled),
                      s.enabled ? "已停用定时任务" : "已启用定时任务")}>
                    {s.enabled ? <Pause size={14} /> : <Play size={14} />}{s.enabled ? "停用" : "启用"}
                  </button>
                  <button className="btn-edge" disabled={busy}
                    onClick={() => void act(s.schedule_id, () => api.runSchedule(s.schedule_id), "已立即执行一次")}>
                    <Play size={14} />立即执行
                  </button>
                  <button className="btn-danger" disabled={busy} onClick={() => remove(s)}><Trash2 size={14} />删除</button>
                </div>
              </div>

              <div className="row wrap" style={{ marginTop: 8 }}>
                <span className="tag">下次执行：{s.enabled && s.next_run_at ? scheduleTime(s.next_run_at, s.timezone).replace("T", " ") : "—"}</span>
                <span className="tag">单次预算：{formatCost(s.per_run_cost_usd, true)}</span>
                <span className="tag">累计预算：{s.total_budget_usd === null ? "不限" : formatCost(s.total_budget_usd, true)}</span>
                <span className="tag">已用：{formatCost(s.spent_usd, true)}</span>
                {s.total_budget_usd !== null ? <span className="tag">剩余：{formatCost(s.remaining_budget_usd, true)}</span> : null}
                <span className="tag">执行记录：{s.runs_count}</span>
                {s.unfinished_runs > 0 ? <span className="tag status-running">进行中实例：{s.unfinished_runs}</span> : null}
                {s.last_task_id ? (
                  <button className="btn-edge" onClick={() => onSelectTask(String(s.last_task_id))}>最近实例</button>
                ) : null}
                <button className="btn-edge" onClick={() => void toggleExpand(s.schedule_id)}>
                  {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}历史
                </button>
              </div>

              {open ? (
                <div style={{ marginTop: 10, display: "flex", flexDirection: "column", gap: 6 }}>
                  {runList.length === 0 ? <small className="muted">暂无执行记录。</small> : [...runList].reverse().map((run) => (
                    <div key={run.run_id} className="spread wrap" style={{ fontSize: 12, padding: "6px 8px", background: "var(--card-2)", borderRadius: 8 }}>
                      <div className="row wrap">
                        <span className="mono">{formatDateTime(run.scheduled_for)}</span>
                        <span className="tag">{run.trigger === "manual" ? "手动" : "计划"}</span>
                        <span className="tag">{RUN_STATUS_LABELS[run.status] || run.status}</span>
                        {run.error ? <small style={{ color: "var(--amber)" }}>{run.error}</small> : null}
                      </div>
                      <div className="row wrap">
                        {run.cost_usd !== null && run.cost_usd !== undefined ? <small className="mono">{formatCost(run.cost_usd, true)}</small> : null}
                        {run.task_id ? (
                          <button className="btn-edge" style={{ padding: "2px 8px", fontSize: 12 }}
                            onClick={() => onSelectTask(String(run.task_id))}>查看任务</button>
                        ) : null}
                      </div>
                    </div>
                  ))}
                </div>
              ) : null}
            </div>
          );
        })
      )}
    </div>
  );
}
