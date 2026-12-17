import { useState, type FormEvent } from "react";
import { ChevronRight, FileText, KeyRound, Layers, Play, Search, X } from "lucide-react";
import type {
  CreateTaskInput,
  FilePreviewResponse,
  ModelProfilePublic,
  TaskListItem,
} from "../types";
import { DeliveryEditor, deliveryChecks, HandoffEditor, handoffText, type FileRule } from "./AutomationFields";
import { formatBytes, formatCost, statusLabel } from "../utils";

export type ChatDraft = Pick<CreateTaskInput, "task" | "workdir" | "provider">;

interface CreateTaskModalProps {
  automation: boolean;
  initial: ChatDraft & { followups?: string[]; reference?: string } & Pick<CreateTaskInput, "source_chat_id" | "sandbox" | "airgap" | "profile">;
  models: ModelProfilePublic[];
  defaultModel: string;
  defaultProfile?: "security" | "objective" | "neutral";
  onClose: () => void;
  onSubmit: (input: CreateTaskInput) => Promise<void>;
}

function LimitField({ label, value, onChange, unlimited, onToggle, min, step = 1 }: {
  label: string; value: string; onChange: (value: string) => void;
  unlimited: boolean; onToggle: (checked: boolean) => void; min: number; step?: number;
}) {
  return (
    <div className="field-label">
      <div className="limit-heading">
        <span>{label}</span>
        <label>
          <input type="checkbox" aria-label={label + "不限"} checked={unlimited}
            onChange={(e) => onToggle(e.target.checked)} />不限
        </label>
      </div>
      <input className="field-input" type="number" aria-label={label} min={min} step={step}
        disabled={unlimited} required={!unlimited} placeholder={unlimited ? "不限" : undefined}
        value={unlimited ? "" : value} onChange={(e) => onChange(e.target.value)} />
    </div>
  );
}

export function CreateTaskModal({
  initial, automation,
  models,
  defaultModel,
  defaultProfile = "neutral",
  onClose,
  onSubmit,
}: CreateTaskModalProps) {
  const [title, setTitle] = useState("");
  const [task, setTask] = useState(initial.task);
  const [workdir, setWorkdir] = useState(initial.workdir);
  const kind = automation ? "campaign" : "run";
  const [rules, setRules] = useState<FileRule[]>([]);
  const [review, setReview] = useState(true);
  const [handoff, setHandoff] = useState({
    notes: initial.followups?.join("\n\n") ?? "", constraints: "", decisions: "", progress: "", remaining: "", output: "",
  });
  const [minutes, setMinutes] = useState("30");
  const [waves, setWaves] = useState("6");
  const [profile, setProfile] = useState<"security" | "objective" | "neutral">(initial.profile || defaultProfile);
  const [mode, setMode] = useState<"audit" | "ctf">("audit");
  const [provider, setProvider] = useState(initial.provider || defaultModel || "deepseek");
  const [sandbox, setSandbox] = useState<"local" | "docker">(initial.sandbox ?? "local");
  const [effort, setEffort] = useState<"low" | "medium" | "high">("medium");
  const [maxTurns, setMaxTurns] = useState("60");
  const [maxCost, setMaxCost] = useState("0.40");
  const [noTime, setNoTime] = useState(false);
  const [noWaves, setNoWaves] = useState(false);
  const [noTurns, setNoTurns] = useState(false);
  const [noCost, setNoCost] = useState(false);
  const [enableGoal, setEnableGoal] = useState(true);
  const [enableTeam, setEnableTeam] = useState(false);
  const [settlement, setSettlement] = useState(true);
  const [airgap, setAirgap] = useState(initial.airgap ?? false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!task.trim() || !workdir.trim()) {
      setError("请填写任务目标与工作区路径。");
      return;
    }
    setSubmitting(true);
    setError("");
    try {
      await onSubmit({
        task: task.trim() + (initial.source_chat_id ? handoffText(handoff) : ""),
        workdir: workdir.trim(),
        kind,
        interaction_mode: automation ? "autonomous" : "chat",
        source_chat_id: initial.source_chat_id,
        ...(automation ? {
          delivery_checks: deliveryChecks(rules, review),
          max_waves: noWaves ? "unlimited" as const : Number(waves),
          wave_max_turns: noTurns ? null : Number(maxTurns),
          max_wall_s: noTime ? "unlimited" as const : Number(minutes) * 60,
        } : {}),
        title: title.trim() || undefined,
        profile,
        mode,
        provider: provider || undefined,
        sandbox,
        effort,
        airgap,
        max_turns: automation && noTurns ? null : Number(maxTurns),
        max_total_cost: automation && noCost ? "unlimited" : Number(maxCost),
        enable_goal_tool: enableGoal,
        enable_team_tool: enableTeam,
        settlement_enabled: settlement,
      });
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className={automation ? "modal-card wide" : "modal-card"} onClick={(e) => e.stopPropagation()}>
        <div className="spread" style={{ marginBottom: 14 }}>
          <h2>{initial.source_chat_id ? "转为自动化任务" : automation ? "新建自动化任务" : "聊天设置"}</h2>
          <button className="btn-icon" onClick={onClose} aria-label="关闭">
            <X size={16} />
          </button>
        </div>

        <form onSubmit={handleSubmit} style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <label className="field-label">
            {automation ? "任务目标" : "本次请求"}
            {initial.source_chat_id && <small>原聊天将保留。请核对目标与全部补充，删除已经失效的要求。</small>}
            <textarea
              className="field-textarea"
              rows={automation ? 2 : 3}
              required
              placeholder="例如，给这个项目整理一份快速入门文档。"
              value={task}
              onChange={(e) => setTask(e.target.value)}
            />
          </label>

          {initial.source_chat_id && <HandoffEditor value={handoff} change={setHandoff}
            count={initial.followups?.length ?? 0} reference={initial.reference} />}

          <div className="form-grid">
            <label className="field-label">
              目标工作区路径（workdir）
              <input
                className="field-input mono"
                required
                readOnly={!!initial.source_chat_id}
                value={workdir}
                onChange={(e) => setWorkdir(e.target.value)}
              />
            </label>
            <label className="field-label">
              任务标题（可选）
              <input
                className="field-input"
                placeholder="留空自动按目录与模式命名"
                value={title}
                onChange={(e) => setTitle(e.target.value)}
              />
            </label>
          </div>

          {automation && <DeliveryEditor rules={rules} change={setRules} review={review} setReview={setReview} />}
          {automation && (
            <div className="form-grid automation-limits" role="group" aria-label="任务上限">
              <LimitField label="最长运行时间（分钟）" value={minutes} onChange={setMinutes}
                min={2} unlimited={noTime} onToggle={setNoTime} />
              <LimitField label="最多执行周期" value={waves} onChange={setWaves}
                min={1} unlimited={noWaves} onToggle={setNoWaves} />
              <LimitField label="每周期轮次" value={maxTurns} onChange={setMaxTurns}
                min={1} unlimited={noTurns} onToggle={setNoTurns} />
              <LimitField label="预算（USD，0 仅免费）" value={maxCost} onChange={setMaxCost}
                min={0} step={0.01} unlimited={noCost} onToggle={setNoCost} />
              {noCost && <small role="status" className="limit-notice">
                本任务不设费用上限，付费模型可能持续扣费。已设置的全局日、月预算仍生效。
              </small>}
            </div>
          )}
          <div className="form-grid">
            <label className="field-label">
              配置档（profile）
              <select
                className="field-select"
                value={profile}
                onChange={(e) => setProfile(e.target.value as "security" | "objective" | "neutral")}
              >
                <option value="security">security（安全审计包）</option>
                <option value="objective">objective（仅客观事实反馈）</option>
                <option value="neutral">neutral（通用任务）</option>
              </select>
            </label>
            <label className="field-label">
              模型别名（provider）
              <select className="field-select" value={provider} onChange={(e) => setProvider(e.target.value)}>
                {models.map((m) => (
                  <option key={m.alias} value={m.alias}>
                    {m.alias} ({m.model}) {m.pricing_status === "free" ? "[free]" : ""}
                  </option>
                ))}
              </select>
            </label>
            <label className="field-label">
              沙箱环境（sandbox）
              <select
                className="field-select"
                value={sandbox}
                onChange={(e) => setSandbox(e.target.value as "local" | "docker")}
              >
                <option value="local">local（本地隔离工作区）</option>
                <option value="docker">docker（容器沙箱）</option>
              </select>
            </label>
            <label className="field-label">
              领域模式 / 推理强度
              <div className="row">
                <select
                  className="field-select"
                  value={mode}
                  onChange={(e) => setMode(e.target.value as "audit" | "ctf")}
                >
                  <option value="audit">audit</option>
                  <option value="ctf">ctf</option>
                </select>
                <select
                  className="field-select"
                  value={effort}
                  onChange={(e) => setEffort(e.target.value as "low" | "medium" | "high")}
                >
                  <option value="low">low</option>
                  <option value="medium">medium</option>
                  <option value="high">high</option>
                </select>
              </div>
            </label>
            {!automation && <label className="field-label">
              最大轮次 / 预算上限（USD，0 仅免费）
              <div className="row">
                <input
                  className="field-input mono"
                  type="number"
                  min={1} required
                  value={maxTurns}
                  onChange={(e) => setMaxTurns(e.target.value)}
                  placeholder="turns"
                />
                <input
                  className="field-input mono"
                  type="number"
                  min={0} required
                  step="0.01"
                  value={maxCost}
                  onChange={(e) => setMaxCost(e.target.value)}
                  placeholder="USD"
                />
              </div>
            </label>}
          </div>

          <div className="row wrap" style={{ gap: 16, paddingTop: 4 }}>
            <label className="row" style={{ gap: 6, cursor: "pointer" }}>
              <input type="checkbox" checked={enableGoal} onChange={(e) => setEnableGoal(e.target.checked)} />
              <span>原生 Goal 工具</span>
            </label>
            <label className="row" style={{ gap: 6, cursor: "pointer" }}>
              <input type="checkbox" checked={enableTeam} onChange={(e) => setEnableTeam(e.target.checked)} />
              <span>原生 Team 自组织</span>
            </label>
            <label className="row" style={{ gap: 6, cursor: "pointer" }}>
              <input type="checkbox" checked={settlement} onChange={(e) => setSettlement(e.target.checked)} />
              <span>Bounded Settlement</span>
            </label>
            <label className="row" style={{ gap: 6, cursor: "pointer" }}>
              <input type="checkbox" checked={airgap} onChange={(e) => setAirgap(e.target.checked)} />
              <span>Airgap（离线隔离）</span>
            </label>
          </div>

          {error ? (
            <div style={{ color: "var(--red)", fontSize: 13 }}>{error}</div>
          ) : null}

          <div className="spread task-form-actions">
            <small>{automation ? "关闭网页或服务后仍会在后台运行。请确认工作区、执行环境与预算。" : "处理当前请求后等待下一条消息。"}</small>
            <div className="row">
              <button type="button" className="btn-edge" onClick={onClose}>
                取消
              </button>
              <button type="submit" className="btn-primary" disabled={submitting}>
                <Play size={14} />
                <span>{submitting ? "启动中…" : automation ? "确认并启动" : "发送消息"}</span>
              </button>
            </div>
          </div>
        </form>
      </div>
    </div>
  );
}

interface SearchModalProps {
  tasks: TaskListItem[];
  onClose: () => void;
  onSelect: (taskId: string) => void;
}

export function SearchModal({ tasks, onClose, onSelect }: SearchModalProps) {
  const [q, setQ] = useState("");
  const needle = q.trim().toLowerCase();
  const filtered = tasks.filter(
    (t) =>
      !needle ||
      t.task_id.toLowerCase().includes(needle) ||
      (t.title || "").toLowerCase().includes(needle) ||
      (t.objective || "").toLowerCase().includes(needle) ||
      (t.provider_alias || "").toLowerCase().includes(needle),
  );

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal-card" onClick={(e) => e.stopPropagation()}>
        <div className="spread" style={{ marginBottom: 12 }}>
          <div className="row">
            <Search size={16} />
            <h2>搜索任务</h2>
          </div>
          <button className="btn-icon" onClick={onClose} aria-label="关闭">
            <X size={16} />
          </button>
        </div>
        <input
          autoFocus
          className="field-input"
          placeholder="输入任务 ID、标题、目标或模型别名…"
          value={q}
          onChange={(e) => setQ(e.target.value)}
        />
        <div style={{ marginTop: 12, maxHeight: "50vh", overflowY: "auto" }}>
          {filtered.length === 0 ? (
            <p className="muted" style={{ padding: 12 }}>
              没有匹配的任务。
            </p>
          ) : (
            filtered.map((t) => (
              <button
                key={t.task_id}
                className="task-row"
                onClick={() => {
                  onSelect(t.task_id);
                  onClose();
                }}
              >
                <div className="row grow" style={{ minWidth: 0 }}>
                  <Layers size={15} />
                  <div className="grow" style={{ minWidth: 0 }}>
                    <div style={{ fontWeight: 600 }}>{t.title || t.task_id}</div>
                    <small className="mono">{t.task_id}</small>
                  </div>
                </div>
                <span className={`tag status-${t.status}`}>
                  <span className="dot" />
                  {statusLabel(t.status)}
                </span>
                <small>{formatCost(t.summary?.cost_usd, t.summary?.cost_known ?? true)}</small>
                <ChevronRight size={15} />
              </button>
            ))
          )}
        </div>
      </div>
    </div>
  );
}

interface FilePreviewModalProps {
  preview: FilePreviewResponse;
  onClose: () => void;
}

export function FilePreviewModal({ preview, onClose }: FilePreviewModalProps) {
  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal-card wide" onClick={(e) => e.stopPropagation()}>
        <div className="spread" style={{ marginBottom: 12 }}>
          <div className="row">
            <FileText size={16} style={{ color: "var(--blue)" }} />
            <h2 className="mono">{preview.path}</h2>
            <span className="tag">{preview.root}</span>
            <small>{formatBytes(preview.size_bytes)}</small>
            {preview.truncated ? <span className="tag">已截断预览</span> : null}
          </div>
          <button className="btn-icon" onClick={onClose} aria-label="关闭">
            <X size={16} />
          </button>
        </div>
        <pre className="code-block">{preview.content}</pre>
      </div>
    </div>
  );
}

interface AuthModalProps {
  initialToken: string;
  onClose: () => void;
  onSave: (token: string) => void;
}

export function AuthModal({ initialToken, onClose, onSave }: AuthModalProps) {
  const [token, setToken] = useState(initialToken);
  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal-card" onClick={(e) => e.stopPropagation()}>
        <div className="spread" style={{ marginBottom: 12 }}>
          <div className="row">
            <KeyRound size={16} />
            <h2>Workbench 访问令牌</h2>
          </div>
          <button className="btn-icon" onClick={onClose} aria-label="关闭">
            <X size={16} />
          </button>
        </div>
        <p className="muted" style={{ marginBottom: 12 }}>
          当前后端启用了 Token 鉴权（`--token` / `RILL_UI_TOKEN`），令牌仅保存在当前浏览器 localStorage。
        </p>
        <input
          className="field-input mono"
          type="password"
          placeholder="输入访问令牌"
          value={token}
          onChange={(e) => setToken(e.target.value)}
        />
        <div className="spread" style={{ marginTop: 16 }}>
          <button
            className="btn-danger"
            onClick={() => {
              onSave("");
              onClose();
            }}
          >
            清除令牌
          </button>
          <div className="row">
            <button className="btn-edge" onClick={onClose}>
              取消
            </button>
            <button
              className="btn-primary"
              onClick={() => {
                onSave(token);
                onClose();
              }}
            >
              保存并重连
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
