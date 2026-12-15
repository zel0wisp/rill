import { useState, type FormEvent } from "react";
import { Download, FileText, Send, Users } from "lucide-react";
import type { RillEvent, TaskArtifact, TeamMember } from "../types";
import { downloadText, formatBytes, formatClock, formatCost } from "../utils";

export function ActivityTimelineView({ events }: { events: RillEvent[] }) {
  const [filterType, setFilterType] = useState("");
  const visible = filterType
    ? events.filter((e) => e.type.toLowerCase().includes(filterType.toLowerCase()))
    : events;

  return (
    <div className="box">
      <div className="spread wrap" style={{ marginBottom: 14 }}>
        <h2>结构化活动时间线（{visible.length}）</h2>
        <input
          className="field-input"
          style={{ maxWidth: 240 }}
          placeholder="按事件类型过滤，如 goal / tool / team"
          value={filterType}
          onChange={(e) => setFilterType(e.target.value)}
        />
      </div>

      {visible.length === 0 ? (
        <p className="muted">暂无匹配的事件记录。</p>
      ) : (
        <div>
          {visible.map((ev) => (
            <div key={ev.seq} className="step">
              <div className="step-badge">{ev.seq}</div>
              <div className="mono muted" style={{ fontSize: 12, lineHeight: "22px" }}>
                {formatClock(ev.ts)}
              </div>
              <div>
                <div className="row wrap" style={{ gap: 8 }}>
                  <strong className="mono" style={{ fontSize: 13 }}>
                    {ev.type}
                  </strong>
                  <span className="tag">{ev.actor}</span>
                </div>
                {Object.keys(ev.payload || {}).length > 0 ? (
                  <p className="muted step-detail mono" style={{ fontSize: 12, marginTop: 4 }}>
                    {JSON.stringify(ev.payload)}
                  </p>
                ) : null}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export function TeamSteerView({
  members,
  onSteer,
}: {
  members: TeamMember[];
  onSteer: (member: string, message: string) => Promise<boolean>;
}) {
  const [memberName, setMemberName] = useState(members[0]?.name || "");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const target = (memberName || members[0]?.name || "").trim();
    if (!target || !message.trim()) return;
    setBusy(true);
    try {
      if (await onSteer(target, message.trim())) setMessage("");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <div className="box">
        <div className="spread" style={{ marginBottom: 12 }}>
          <div className="row">
            <Users size={16} style={{ color: "var(--green)" }} />
            <h2>自组织 Team 成员（{members.length}）</h2>
          </div>
        </div>
        {members.length === 0 ? (
          <p className="muted">
            当前任务尚未派生 Team 成员。仍可通过下方表单向指定成员邮箱写入实时/持久化 Steer 指令。
          </p>
        ) : (
          <div style={{ display: "grid", gap: 10 }}>
            {members.map((m) => (
              <div key={m.name} className="box" style={{ padding: 12, background: "var(--card-2)" }}>
                <div className="spread wrap">
                  <div className="row">
                    <strong className="mono">{m.name}</strong>
                    {m.role ? <span className="tag">{m.role}</span> : null}
                  </div>
                  <div className="row">
                    <span className="tag">{m.status || "done"}</span>
                    <small className="mono">turns: {m.turns ?? 0}</small>
                    <small className="mono">{formatCost(m.cost_usd, m.cost_usd !== null && m.cost_usd !== undefined)}</small>
                  </div>
                </div>
                {m.summary ? <p className="muted" style={{ marginTop: 6 }}>{m.summary}</p> : null}
              </div>
            ))}
          </div>
        )}
      </div>

      <form className="box" onSubmit={handleSubmit} style={{ display: "flex", flexDirection: "column", gap: 10 }}>
        <h3>发送实时纠偏（Team Steer）</h3>
        <div className="form-grid">
          <label className="field-label">
            目标成员名称
            <input
              className="field-input mono"
              placeholder="例如：parser-auditor"
              value={memberName}
              onChange={(e) => setMemberName(e.target.value)}
              required
            />
          </label>
          <label className="field-label">
            纠偏指令
            <input
              className="field-input"
              placeholder="例如：重点核查 parse_header 长度溢出与边界校验"
              readOnly={busy} value={message}
              onChange={(e) => setMessage(e.target.value)}
              required
            />
          </label>
        </div>
        <div className="row">
          <button type="submit" className="btn-primary" disabled={busy}>
            <Send size={14} />
            <span>{busy ? "发送中…" : "发送 Steer 指令"}</span>
          </button>
        </div>
      </form>
    </div>
  );
}

export function ArtifactsView({
  artifacts,
  onPreviewFile,
}: {
  artifacts: TaskArtifact[];
  onPreviewFile: (path: string, root: "workdir" | "session") => Promise<void>;
}) {
  const [customPath, setCustomPath] = useState("");
  const [root, setRoot] = useState<"workdir" | "session">("workdir");

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <div className="box">
        <h2 style={{ marginBottom: 10 }}>会话产物列表（{artifacts.length}）</h2>
        {artifacts.length === 0 ? (
          <p className="muted">尚无已落盘的标准会话产物。</p>
        ) : (
          <div className="file-list">
            {artifacts.map((a) => (
              <button
                key={a.path}
                className="file-item"
                onClick={() => void onPreviewFile(a.path, a.root)}
              >
                <span className="row">
                  <FileText size={15} style={{ color: "var(--blue)" }} />
                  <span className="mono">{a.path}</span>
                </span>
                <small>{formatBytes(a.size_bytes)}</small>
              </button>
            ))}
          </div>
        )}
      </div>

      <form
        className="box"
        onSubmit={(e) => {
          e.preventDefault();
          if (customPath.trim()) void onPreviewFile(customPath.trim(), root);
        }}
        style={{ display: "flex", flexDirection: "column", gap: 10 }}
      >
        <h3>安全只读文件预览（受限于工作区/会话目录）</h3>
        <div className="row wrap">
          <select
            className="field-select"
            style={{ width: 130 }}
            value={root}
            onChange={(e) => setRoot(e.target.value as "workdir" | "session")}
          >
            <option value="workdir">workdir</option>
            <option value="session">session</option>
          </select>
          <input
            className="field-input mono grow"
            placeholder="输入相对路径，例如 src/parser.c 或 AUDIT_REPORT.json"
            value={customPath}
            onChange={(e) => setCustomPath(e.target.value)}
          />
          <button type="submit" className="btn-primary">
            预览文件
          </button>
        </div>
      </form>
    </div>
  );
}

export function RawEventsView({ taskId, events }: { taskId: string; events: RillEvent[] }) {
  const jsonl = events.map((e) => JSON.stringify(e)).join("\n");
  return (
    <div className="box">
      <div className="spread wrap" style={{ marginBottom: 10 }}>
        <h2>原始事件流 JSONL（{events.length} 条）</h2>
        <button
          className="btn-edge"
          onClick={() => downloadText(`${taskId}-events.jsonl`, jsonl, "application/x-ndjson")}
        >
          <Download size={14} />
          <span>下载 events.jsonl</span>
        </button>
      </div>
      <pre className="code-block">{jsonl || "暂无事件。"}</pre>
    </div>
  );
}
