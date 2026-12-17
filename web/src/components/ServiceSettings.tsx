import { useCallback, useEffect, useState, type ReactNode } from "react";
import {
  Play,
  RefreshCw,
  RotateCcw,
  Square,
  Terminal,
  Trash2,
} from "lucide-react";
import { api, ApiError } from "../api";
import type {
  BudgetEntry,
  BudgetResponse,
  WorkerAutostartResponse,
  WorkerConfig,
  WorkerStatus,
} from "../types";
import { formatCost, formatDateTime } from "../utils";

function errText(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  return err instanceof Error ? err.message : String(err);
}

function Field({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
  return (
    <label className="field-label">
      {label}
      {children}
      {hint ? <small className="muted">{hint}</small> : null}
    </label>
  );
}

// ---------------------------------------------------------------------------
// 后台服务 (resident worker + autostart)
// ---------------------------------------------------------------------------

interface WorkerSettingsProps {
  onToast: (message: string) => void;
}

export function WorkerSettings({ onToast }: WorkerSettingsProps) {
  const [status, setStatus] = useState<WorkerStatus | null>(null);
  const [autostart, setAutostart] = useState<WorkerAutostartResponse | null>(null);
  const [logs, setLogs] = useState<{ path: string; lines: string[] } | null>(null);
  const [showLogs, setShowLogs] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [form, setForm] = useState<WorkerConfig | null>(null);
  const [dryRun, setDryRun] = useState(false);

  const refresh = useCallback(async (silent = false) => {
    try {
      const [st, auto, cfg] = await Promise.all([api.workerStatus(), api.workerAutostart(), api.workerConfig()]);
      setStatus(st);
      setAutostart(auto);
      setForm((prev) => prev ?? cfg.config);
      setError("");
      if (showLogs) setLogs(await api.workerLogs(120));
    } catch (err) {
      if (!silent) setError(errText(err));
    }
  }, [showLogs]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const control = async (fn: () => Promise<unknown>, ok: string) => {
    setBusy(true);
    try {
      await fn();
      onToast(ok);
      await refresh(true);
    } catch (err) {
      setError(errText(err));
      onToast(errText(err));
    } finally {
      setBusy(false);
    }
  };

  const saveForm = async () => {
    if (!form) return;
    setBusy(true);
    try {
      const res = await api.updateWorkerConfig({ worker: form.worker, recovery: form.recovery });
      setForm(res.config);
      onToast("已保存后台服务配置（部分设置需重启 Worker 生效）");
      await refresh(true);
    } catch (err) {
      setError(errText(err));
      onToast(errText(err));
    } finally {
      setBusy(false);
    }
  };

  const w = form?.worker || {};
  const setW = (key: string, value: number | boolean) =>
    setForm((prev) => prev ? { ...prev, worker: { ...prev.worker, [key]: value } } : prev);

  const budget = status?.budget;
  const autoStatus = autostart?.status;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      {error ? <div className="box" role="alert">{error}</div> : null}

      <div className="box">
        <div className="spread wrap" style={{ marginBottom: 10 }}>
          <h2>常驻 Worker 状态</h2>
          <div className="row wrap">
            <button className="btn-edge" disabled={busy} onClick={() => void refresh()}>
              <RefreshCw size={14} />刷新
            </button>
            {status?.online ? (
              <>
                <button className="btn-edge" disabled={busy}
                  onClick={() => void control(() => api.workerRestart(), "已重启后台 Worker")}>
                  <RotateCcw size={14} />重启
                </button>
                <button className="btn-danger" disabled={busy}
                  onClick={() => void control(() => api.workerStop({}), "已停止后台 Worker")}>
                  <Square size={14} />停止
                </button>
              </>
            ) : (
              <button className="btn-primary" disabled={busy}
                onClick={() => void control(() => api.workerStart(), "已启动后台 Worker")}>
                <Play size={14} />启动
              </button>
            )}
          </div>
        </div>
        {status ? (
          <div className="form-grid" style={{ gap: 8, fontSize: 13 }}>
            <div className="spread"><span className="muted">在线状态</span>
              <strong className={status.online ? "status-running" : "status-stopped"}>
                {status.online ? "在线" : status.state === "stopped" ? "已停止" : "离线"}
              </strong>
            </div>
            <div className="spread"><span className="muted">PID / 实例</span>
              <span className="mono">{status.pid ?? "-"} · {status.worker_id || "-"}</span>
            </div>
            <div className="spread"><span className="muted">最近心跳</span>
              <span className="mono">
                {status.heartbeat_at
                  ? `${formatDateTime(status.heartbeat_at)}（${status.heartbeat_age_s ?? "?"}s 前）`
                  : "-"}
              </span>
            </div>
            <div className="spread"><span className="muted">活跃任务 / 排队</span>
              <span className="mono">{status.active_count} / {status.queue_length}</span>
            </div>
            <div className="spread"><span className="muted">最大并发（全局 / 每工作区）</span>
              <span className="mono">{status.max_concurrent_tasks} / {status.max_concurrent_tasks_per_workspace}</span>
            </div>
            <div className="spread"><span className="muted">今日已用 / 剩余</span>
              <span className="mono">
                {formatCost(budget?.today_spent_usd, budget?.day?.cost_known ?? true)} /{" "}
                {budget?.today_remaining_usd === null || budget?.today_remaining_usd === undefined
                  ? "不限" : formatCost(budget.today_remaining_usd, true)}
              </span>
            </div>
            <div className="spread"><span className="muted">本月已用 / 剩余</span>
              <span className="mono">
                {formatCost(budget?.month_spent_usd, budget?.month?.cost_known ?? true)} /{" "}
                {budget?.month_remaining_usd === null || budget?.month_remaining_usd === undefined
                  ? "不限" : formatCost(budget.month_remaining_usd, true)}
              </span>
            </div>
            <div className="spread"><span className="muted">自动恢复 / 最大重试</span>
              <span className="mono">{status.auto_recover ? "开启" : "关闭"} / {status.max_retries}</span>
            </div>
            <div className="spread"><span className="muted">开机自启</span>
              <span className="mono">
                {autoStatus?.supported
                  ? autoStatus.enabled ? "已启用" : autoStatus.installed ? "已安装未启用" : "未启用"
                  : "当前平台不支持"}
              </span>
            </div>
          </div>
        ) : (
          <small className="muted">正在读取 Worker 状态…</small>
        )}
        {status?.active_tasks?.length ? (
          <small className="muted" style={{ display: "block", marginTop: 8 }}>
            活跃任务：{status.active_tasks.join(", ")}
          </small>
        ) : null}
        <div className="row" style={{ marginTop: 10 }}>
          <button className="btn-edge" onClick={() => {
            const next = !showLogs;
            setShowLogs(next);
            if (next) void api.workerLogs(120).then(setLogs).catch((err) => onToast(errText(err)));
          }}>
            <Terminal size={14} />{showLogs ? "收起日志" : "查看日志"}
          </button>
        </div>
        {showLogs ? (
          <div style={{ marginTop: 8 }}>
            <small className="mono muted">{logs?.path || status?.log_path}</small>
            <pre className="mono" style={{ maxHeight: 220, overflow: "auto", fontSize: 12, marginTop: 6, whiteSpace: "pre-wrap" }}>
              {logs?.lines?.length ? logs.lines.join("\n") : "（暂无日志）"}
            </pre>
          </div>
        ) : null}
      </div>

      <div className="box">
        <h2 style={{ marginBottom: 8 }}>Worker 配置</h2>
        <div className="form-grid">
          <Field label="最大并发任务数">
            <input className="field-input" type="number" min={1} value={Number(w.max_concurrent_tasks ?? 1)}
              onChange={(e) => setW("max_concurrent_tasks", Math.max(1, Number(e.target.value)))} />
          </Field>
          <Field label="每工作区最大并发">
            <input className="field-input" type="number" min={1} value={Number(w.max_concurrent_tasks_per_workspace ?? 1)}
              onChange={(e) => setW("max_concurrent_tasks_per_workspace", Math.max(1, Number(e.target.value)))} />
          </Field>
          <Field label="心跳间隔（秒）">
            <input className="field-input" type="number" min={1} value={Number(w.heartbeat_interval_s ?? 5)}
              onChange={(e) => setW("heartbeat_interval_s", Math.max(1, Number(e.target.value)))} />
          </Field>
          <Field label="领取轮询间隔（秒）">
            <input className="field-input" type="number" min={1} value={Number(w.poll_interval_s ?? 0.5)}
              onChange={(e) => setW("poll_interval_s", Math.max(1, Number(e.target.value)))} />
          </Field>
          <Field label="错过触发宽限期（秒）">
            <input className="field-input" type="number" min={1} value={Number(w.misfire_grace_s ?? 300)}
              onChange={(e) => setW("misfire_grace_s", Math.max(1, Number(e.target.value)))} />
          </Field>
          <Field label="优雅停止等待（秒）">
            <input className="field-input" type="number" min={1} value={Number(w.shutdown_grace_s ?? 30)}
              onChange={(e) => setW("shutdown_grace_s", Math.max(1, Number(e.target.value)))} />
          </Field>
        </div>
        <div className="row" style={{ marginTop: 10 }}>
          <button className="btn-primary" disabled={busy || !form} onClick={() => void saveForm()}>保存配置</button>
          <small className="muted">并发与心跳等设置需重启后台 Worker 后生效；修改不会重置已消费预算。</small>
        </div>
      </div>

      <div className="box">
        <h2 style={{ marginBottom: 6 }}>开机自启（可选，默认关闭）</h2>
        {autostart ? (
          <>
            <div className="form-grid" style={{ fontSize: 13 }}>
              <div className="spread"><span className="muted">平台 / 支持</span>
                <span className="mono">{autostart.status.platform} · {autostart.status.supported ? "支持" : "不支持"}</span>
              </div>
              <div className="spread"><span className="muted">注册方式</span>
                <span className="mono">{autostart.plan.method || "-"}</span>
              </div>
              <div className="spread"><span className="muted">当前状态</span>
                <span className="mono">
                  {autostart.status.supported
                    ? autostart.status.enabled ? "已启用" : autostart.status.installed ? "已安装未启用" : "未启用"
                    : "-"}
                </span>
              </div>
              <div className="spread"><span className="muted">需要管理员权限</span>
                <span className="mono">{autostart.plan.admin_required ? "是" : "否（用户级）"}</span>
              </div>
            </div>
            {autostart.plan.target ? (
              <small className="mono muted" style={{ display: "block", marginTop: 6 }}>{autostart.plan.target}</small>
            ) : null}
            {autostart.status.detail ? (
              <small className="muted" style={{ display: "block", marginTop: 4 }}>{autostart.status.detail}</small>
            ) : null}
            <div className="row wrap" style={{ marginTop: 10 }}>
              <button className="btn-primary" disabled={busy || !autostart.status.supported}
                onClick={() => void control(async () => {
                  const res = await api.enableAutostart(dryRun);
                  if (res.ok === false) throw new Error("注册命令返回失败，请检查后端命令结果");
                  return res;
                }, dryRun ? "已完成开机自启预演（未修改系统）" : "已启用开机自启")}>
                启用开机自启
              </button>
              <button className="btn-edge" disabled={busy || !autostart.status.supported}
                onClick={() => void control(async () => {
                  const res = await api.disableAutostart(dryRun);
                  if (res.ok === false) throw new Error("停用注册命令返回失败");
                  return res;
                }, dryRun ? "已完成停用预演（未修改系统）" : "已停用开机自启")}>
                <Trash2 size={14} />停用并移除注册
              </button>
              <label className="row" style={{ gap: 4 }}>
                <input type="checkbox" checked={dryRun} onChange={(e) => setDryRun(e.target.checked)} />
                仅预演（dry-run，不修改系统）
              </label>
            </div>
            <small className="muted" style={{ display: "block", marginTop: 6 }}>
              用户级注册（Windows 任务计划程序 / macOS LaunchAgent / Linux systemd 用户单元），启动器不包含任何 API Key。
              已在本机验证过的平台以实际状态为准；其他平台请先在对应系统确认。
            </small>
          </>
        ) : (
          <small className="muted">正在读取开机自启状态…</small>
        )}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// 预算与费用 (global daily/monthly budget + ledger entries)
// ---------------------------------------------------------------------------

interface BudgetSettingsProps {
  onToast: (message: string) => void;
  onBudgetChanged?: () => void;
}

export function BudgetSettings({ onToast, onBudgetChanged }: BudgetSettingsProps) {
  const [data, setData] = useState<BudgetResponse | null>(null);
  const [entries, setEntries] = useState<BudgetEntry[]>([]);
  const [daily, setDaily] = useState("");
  const [monthly, setMonthly] = useState("");
  const [timezone, setTimezone] = useState("UTC");
  const [policy, setPolicy] = useState<"block" | "allow">("block");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [dirty, setDirty] = useState(false);

  const refresh = useCallback(async () => {
    try {
      const [b, e] = await Promise.all([api.budget(), api.budgetEntries(100)]);
      setData(b);
      setEntries(e.entries);
      if (!dirty) {
        setDaily(b.settings.daily_limit_usd === null ? "" : String(b.settings.daily_limit_usd));
        setMonthly(b.settings.monthly_limit_usd === null ? "" : String(b.settings.monthly_limit_usd));
        setTimezone(b.settings.timezone);
        setPolicy(b.settings.unknown_pricing_policy);
      }
      setError("");
    } catch (err) {
      setError(errText(err));
    }
  }, [dirty]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const save = async () => {
    const parseLimit = (raw: string, name: string): number | null => {
      if (raw.trim() === "") return null;
      const n = Number(raw);
      if (!Number.isFinite(n) || n < 0) throw new Error(`${name} 必须是非负数字或留空（不限）。`);
      return n;
    };
    setBusy(true);
    try {
      const patch = {
        daily_limit_usd: parseLimit(daily, "每日上限"),
        monthly_limit_usd: parseLimit(monthly, "每月上限"),
        timezone: timezone.trim(),
        unknown_pricing_policy: policy,
      };
      const res = await api.updateBudget(patch);
      setData({ summary: res.summary, settings: res.settings });
      setDirty(false);
      onToast("已保存全局预算设置");
      onBudgetChanged?.();
      await refresh();
    } catch (err) {
      setError(errText(err));
      onToast(errText(err));
    } finally {
      setBusy(false);
    }
  };

  const s = data?.summary;
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      {error ? <div className="box" role="alert">{error}</div> : null}
      <div className="box">
        <div className="spread wrap" style={{ marginBottom: 8 }}>
          <h2>全局预算（跨任务、跨进程共享）</h2>
          {s?.exhausted ? <span className="tag status-failed">已耗尽：{s.exhausted_reason || "达到上限"}</span> : null}
        </div>
        {s ? (
          <div className="form-grid" style={{ fontSize: 13 }}>
            <div className="spread"><span className="muted">今日已用（{s.day.key}）</span>
              <span className="mono">{formatCost(s.day.settled_usd, s.day.cost_known)} / 预占 {formatCost(s.day.reserved_usd, true)}</span>
            </div>
            <div className="spread"><span className="muted">每月已用（{s.month.key}）</span>
              <span className="mono">{formatCost(s.month.settled_usd, s.month.cost_known)} / 预占 {formatCost(s.month.reserved_usd, true)}</span>
            </div>
            <div className="spread"><span className="muted">今日剩余 / 重置</span>
              <span className="mono">{s.day.remaining_usd === null ? "不限" : formatCost(s.day.remaining_usd, true)} · {formatDateTime(s.day_resets_at)}</span>
            </div>
            <div className="spread"><span className="muted">本月剩余 / 重置</span>
              <span className="mono">{s.month.remaining_usd === null ? "不限" : formatCost(s.month.remaining_usd, true)} · {formatDateTime(s.month_resets_at)}</span>
            </div>
            <div className="spread"><span className="muted">进行中预占</span>
              <span className="mono">{s.reservations_count} 笔</span>
            </div>
            <div className="spread"><span className="muted">价格未知调用（今日）</span>
              <span className="mono">{s.unknown_pricing_calls_today}</span>
            </div>
          </div>
        ) : <small className="muted">正在读取预算…</small>}
      </div>

      <div className="box">
        <h2 style={{ marginBottom: 8 }}>限额设置</h2>
        <div className="form-grid">
          <Field label="每日上限（USD，留空不限）">
            <input className="field-input" type="number" min={0} step="0.01" value={daily}
              onChange={(e) => { setDaily(e.target.value); setDirty(true); }} />
          </Field>
          <Field label="每月上限（USD，留空不限）">
            <input className="field-input" type="number" min={0} step="0.01" value={monthly}
              onChange={(e) => { setMonthly(e.target.value); setDirty(true); }} />
          </Field>
          <Field label="重置时区（IANA）" hint="日/月边界按该时区的自然日与自然月计算">
            <input className="field-input" value={timezone} placeholder="Asia/Shanghai"
              onChange={(e) => { setTimezone(e.target.value); setDirty(true); }} />
          </Field>
          <Field label="价格未知的模型调用" hint="存在全局限额时：阻止或在账本中如实记录为未知费用">
            <select className="field-select" value={policy}
              onChange={(e) => { setPolicy(e.target.value as "block" | "allow"); setDirty(true); }}>
              <option value="block">阻止（默认）</option>
              <option value="allow">允许并如实记录</option>
            </select>
          </Field>
        </div>
        <div className="row" style={{ marginTop: 10 }}>
          <button className="btn-primary" disabled={busy} onClick={() => void save()}>保存预算设置</button>
          <button className="btn-edge" onClick={() => { setDirty(false); void refresh(); }}>重新读取</button>
          <small className="muted">上限为 0 表示只允许免费调用。重启 Worker 不会重置已消费金额。</small>
        </div>
      </div>

      <div className="box">
        <div className="spread" style={{ marginBottom: 8 }}>
          <h2>最近账本记录</h2>
          <button className="btn-edge" onClick={() => void refresh()}><RefreshCw size={14} />刷新</button>
        </div>
        {entries.length === 0 ? <small className="muted">暂无预算流水记录。</small> : (
          <div style={{ display: "flex", flexDirection: "column", gap: 4, maxHeight: 260, overflow: "auto", fontSize: 12 }}>
            {[...entries].reverse().map((e, i) => (
              <div key={i} className="spread wrap" style={{ padding: "5px 8px", background: "var(--card-2)", borderRadius: 8 }}>
                <span className="mono">{e.ts ? formatDateTime(e.ts) : (e.day || "-")} · {String(e.kind || e.event || "entry")}</span>
                <span className="mono">
                  {String(e.task_id || "").slice(0, 24)}{" "}
                  {typeof e.amount_usd === "number" ? formatCost(e.amount_usd, true) : ""}
                </span>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// 执行与恢复策略 (recovery + retry backoff)
// ---------------------------------------------------------------------------

interface RecoverySettingsProps {
  onToast: (message: string) => void;
}

export function RecoverySettings({ onToast }: RecoverySettingsProps) {
  const [cfg, setCfg] = useState<WorkerConfig | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    try {
      const res = await api.workerConfig();
      setCfg(res.config);
      setError("");
    } catch (err) {
      setError(errText(err));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const setW = (key: string, value: number | boolean) =>
    setCfg((prev) => prev ? { ...prev, worker: { ...prev.worker, [key]: value } } : prev);
  const setR = (key: string, value: boolean) =>
    setCfg((prev) => prev ? { ...prev, recovery: { ...prev.recovery, [key]: value } } : prev);

  const save = async () => {
    if (!cfg) return;
    setBusy(true);
    try {
      const res = await api.updateWorkerConfig({ worker: cfg.worker, recovery: cfg.recovery });
      setCfg(res.config);
      onToast("已保存执行与恢复策略");
    } catch (err) {
      setError(errText(err));
      onToast(errText(err));
    } finally {
      setBusy(false);
    }
  };

  const w = cfg?.worker || {};
  const r = cfg?.recovery || {};
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      {error ? <div className="box" role="alert">{error}</div> : null}
      <div className="box">
        <h2 style={{ marginBottom: 8 }}>异常恢复与重试</h2>
        <div className="form-grid">
          <label className="row" style={{ gap: 8 }}>
            <input type="checkbox" checked={Boolean(w.auto_recover ?? true)}
              onChange={(e) => setW("auto_recover", e.target.checked)} />
            <span>启用自动恢复与重试（Worker 重启后尝试接管异常中断的任务）</span>
          </label>
          <label className="row" style={{ gap: 8 }}>
            <input type="checkbox" checked={Boolean(r.auto_resume_interrupted ?? false)}
              onChange={(e) => setR("auto_resume_interrupted", e.target.checked)} />
            <span>Worker 异常退出后自动恢复被中断的任务（默认关闭，避免重复外部副作用）</span>
          </label>
          <Field label="最大自动重试次数" hint="仅对可安全重放的任务（尚未产生不确定外部副作用的异常）生效">
            <input className="field-input" type="number" min={0} value={Number(w.max_retries ?? 0)}
              onChange={(e) => setW("max_retries", Math.max(0, Number(e.target.value)))} />
          </Field>
          <Field label="重试退避基数（秒）">
            <input className="field-input" type="number" min={1} value={Number(w.retry_backoff_base_s ?? 5)}
              onChange={(e) => setW("retry_backoff_base_s", Math.max(1, Number(e.target.value)))} />
          </Field>
          <Field label="重试退避上限（秒）" hint="指数退避，遵守服务端 Retry-After">
            <input className="field-input" type="number" min={1} value={Number(w.retry_backoff_max_s ?? 300)}
              onChange={(e) => setW("retry_backoff_max_s", Math.max(1, Number(e.target.value)))} />
          </Field>
          <Field label="任务失联判定（秒）" hint="超过该时间无心跳视为 Worker 崩溃">
            <input className="field-input" type="number" min={1} value={Number(w.stale_after_s ?? 30)}
              onChange={(e) => setW("stale_after_s", Math.max(1, Number(e.target.value)))} />
          </Field>
          <Field label="强停前等待取消确认（秒）">
            <input className="field-input" type="number" min={1} value={Number(w.shutdown_cancel_wait_s ?? 10)}
              onChange={(e) => setW("shutdown_cancel_wait_s", Math.max(1, Number(e.target.value)))} />
          </Field>
        </div>
        <div className="row" style={{ marginTop: 10 }}>
          <button className="btn-primary" disabled={busy || !cfg} onClick={() => void save()}>保存策略</button>
          <button className="btn-edge" onClick={() => void load()}>重新读取</button>
        </div>
        <small className="muted" style={{ display: "block", marginTop: 8 }}>
          恢复时沿用任务原目标、最新目标版本、剩余预算、时间限制、验收与授权；不会因为重启重置预算，
          也不会自动重放存在不确定外部副作用的操作。异常原因与重试记录可在任务详情中查看。
        </small>
      </div>
    </div>
  );
}
