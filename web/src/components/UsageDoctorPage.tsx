import { useState, type FormEvent } from "react";
import { CheckCircle2, RefreshCw, Shield, ShieldOff, XCircle } from "lucide-react";
import type { DoctorResponse, TaskListItem } from "../types";
import { formatCost, formatDuration, statusLabel } from "../utils";

interface UsageDoctorPageProps {
  tasks: TaskListItem[];
  doctor: DoctorResponse | null;
  onRefreshDoctor: (workspace?: string) => Promise<void>;
  onGrantTrust: (workspace: string, note: string, scopes: string[]) => Promise<void>;
  onRevokeTrust: (workspace: string) => Promise<void>;
  onSelectTask: (taskId: string) => void;
}

export function UsageDoctorPage({
  tasks,
  doctor,
  onRefreshDoctor,
  onGrantTrust,
  onRevokeTrust,
  onSelectTask,
}: UsageDoctorPageProps) {
  const [wsInput, setWsInput] = useState(doctor?.workspace || ".");
  const [trustNote, setTrustNote] = useState("");
  const [trustScopes, setTrustScopes] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);

  const totalCost = tasks.reduce((sum, t) => sum + (Number(t.summary?.cost_usd) || 0), 0);
  const totalElapsed = tasks.reduce((sum, t) => sum + (Number(t.summary?.elapsed_s) || 0), 0);
  const totalTurns = tasks.reduce((sum, t) => sum + (Number(t.summary?.turns) || 0), 0);

  const handleTrust = async (e: FormEvent) => {
    e.preventDefault();
    if (!wsInput.trim() || trustScopes.length === 0) return;
    setBusy(true);
    try {
      await onGrantTrust(wsInput.trim(), trustNote.trim(), trustScopes);
      setTrustNote("");
      setTrustScopes([]);
      await onRefreshDoctor(wsInput.trim());
    } finally {
      setBusy(false);
    }
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 18 }}>
      <div>
        <h1>用量统计与环境诊断</h1>
        <small>汇总已记录任务的成本、轮次、耗时，并执行 `rill doctor` 与工作区 Trust 授权管理</small>
      </div>

      <div className="tiles">
        <div className="box">
          <small>总任务数</small>
          <div className="metric-big">{tasks.length}</div>
        </div>
        <div className="box">
          <small>累计已知成本</small>
          <div className="metric-big">{formatCost(totalCost, true)}</div>
        </div>
        <div className="box">
          <small>累计轮次</small>
          <div className="metric-big">{totalTurns}</div>
        </div>
        <div className="box">
          <small>累计耗时</small>
          <div className="metric-big">{formatDuration(totalElapsed)}</div>
        </div>
      </div>

      <div className="box">
        <div className="spread wrap" style={{ marginBottom: 12 }}>
          <h2>环境诊断（Doctor）</h2>
          <div className="row">
            <input
              className="field-input mono"
              style={{ width: 260 }}
              value={wsInput}
              onChange={(e) => setWsInput(e.target.value)}
              placeholder="工作区路径"
            />
            <button
              className="btn-edge"
              onClick={() => void onRefreshDoctor(wsInput.trim() || undefined)}
            >
              <RefreshCw size={14} />
              <span>重新检查</span>
            </button>
          </div>
        </div>
        {!doctor ? (
          <p className="muted">正在加载诊断结果…</p>
        ) : (
          <div style={{ display: "grid", gap: 8 }}>
            {doctor.checks.map((chk) => (
              <div
                key={chk.name}
                className="spread wrap"
                style={{
                  padding: "10px 12px",
                  borderRadius: "var(--control-radius)",
                  background: "var(--card-2)",
                  border: "1px solid var(--border)",
                }}
              >
                <div className="row">
                  {chk.ok ? (
                    <CheckCircle2 size={16} style={{ color: "var(--green)" }} />
                  ) : (
                    <XCircle size={16} style={{ color: "var(--red)" }} />
                  )}
                  <strong className="mono">{chk.name}</strong>
                </div>
                <small>{chk.detail}</small>
              </div>
            ))}
          </div>
        )}
      </div>

      <form className="box" onSubmit={handleTrust} style={{ display: "flex", flexDirection: "column", gap: 10 }}>
        <h2>工作区显式信任门禁（TrustStore）</h2>
        <small>
          未授权仓库中的 `.rill/config.json` 或 `.rill/models.json` 敏感覆盖项默认被阻断，可在此显式授权或撤销。
        </small>
        <div className="form-grid">
          <label className="field-label">
            工作区目录
            <input
              className="field-input mono"
              value={wsInput}
              onChange={(e) => setWsInput(e.target.value)}
              required
            />
          </label>
          <label className="field-label">
            授权备注（可选）
            <input
              className="field-input"
              value={trustNote}
              onChange={(e) => setTrustNote(e.target.value)}
              placeholder="例如：已审计内部仓库"
            />
          </label>
        </div>
        <div className="row wrap">
          {(["config", "models", "skills", "mcp", "plugins"] as const).map((scope) => (
            <label key={scope} className="row" style={{ gap: 6, cursor: "pointer" }}>
              <input
                type="checkbox"
                checked={trustScopes.includes(scope)}
                onChange={() =>
                  setTrustScopes((current) =>
                    current.includes(scope)
                      ? current.filter((item) => item !== scope)
                      : [...current, scope],
                  )
                }
              />
              <span>{scope}</span>
            </label>
          ))}
        </div>
        <div className="row wrap">
          <button type="submit" className="btn-success" disabled={busy || trustScopes.length === 0}>
            <Shield size={14} />
            <span>授予工作区信任</span>
          </button>
          <button
            type="button"
            className="btn-danger"
            disabled={busy || !wsInput.trim()}
            onClick={async () => {
              setBusy(true);
              try {
                await onRevokeTrust(wsInput.trim());
                await onRefreshDoctor(wsInput.trim());
              } finally {
                setBusy(false);
              }
            }}
          >
            <ShieldOff size={14} />
            <span>撤销工作区信任</span>
          </button>
        </div>
      </form>

      <div className="box">
        <h2 style={{ marginBottom: 10 }}>按任务成本与状态明细</h2>
        {tasks.length === 0 ? (
          <p className="muted">暂无任务数据。</p>
        ) : (
          tasks.map((t) => (
            <button key={t.task_id} className="task-row" onClick={() => onSelectTask(t.task_id)}>
              <div className="grow">
                <strong>{t.title || t.task_id}</strong>
                <small className="mono" style={{ display: "block" }}>
                  {t.task_id} · {t.provider_alias || "default"}
                </small>
              </div>
              <div className="row">
                <span className={`tag status-${t.status}`}>
                  <span className="dot" />
                  {statusLabel(t.status)}
                </span>
                <small className="mono">turns: {t.summary?.turns ?? "-"}</small>
                <small className="mono">{formatCost(t.summary?.cost_usd, t.summary?.cost_known ?? true)}</small>
              </div>
            </button>
          ))
        )}
      </div>
    </div>
  );
}
