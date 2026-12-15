import { ArrowUp, Folder, Monitor, Sparkles } from "lucide-react";
import type { ModelProfilePublic } from "../types";
import { useWorkspace, WorkspaceStart, WorkspaceToggle } from "./WorkspacePanel";
import type { SettingsSection } from "./SettingsPage";
import { RillMark } from "./Sidebar";
import type { ChatDraft } from "./TaskModals";

interface NewChatProps {
  draft: ChatDraft;
  onChange: (draft: ChatDraft) => void;
  models: ModelProfilePublic[];
  defaultModel: string;
  onReview: () => void;
  onSearch: () => void;
  onSettings: (section: SettingsSection) => void;
}

export function NewChat({ draft, onChange, models, defaultModel, onReview, onSearch, onSettings }: NewChatProps) {
  const panel = useWorkspace();
  const ready = !!draft.task.trim();
  return (
    <>
      <div className="start-conversation">
        <WorkspaceToggle panel={panel} />
        <div className="new-chat">
          <div className="welcome">
            <RillMark />
            <h1>今天想一起做点什么？</h1>
          </div>
          <form className="start-panel" onSubmit={e => { e.preventDefault(); if (ready) onReview(); }}>
            <div className="workspace-line">
              <Monitor size={16} />本机
              <label>
                <Folder size={16} />工作区
                <input aria-label="工作区路径" placeholder="当前目录 (.)" value={draft.workdir}
                  onChange={e => onChange({ ...draft, workdir: e.target.value })} />
              </label>
            </div>
            <div className="composer">
              <textarea autoFocus rows={2} aria-label="新聊天内容" placeholder="描述你想完成的任务…"
                value={draft.task} onChange={e => onChange({ ...draft, task: e.target.value })}
                onKeyDown={e => {
                  if (e.nativeEvent.isComposing || e.keyCode === 229 || e.key !== "Enter" || e.shiftKey) return;
                  e.preventDefault();
                  if (ready) onReview();
                }} />
              <div className="compose-tools">
                <label className="model-name">
                  <Sparkles size={16} />
                  <select aria-label="选择模型" value={draft.provider || defaultModel}
                    onChange={e => onChange({ ...draft, provider: e.target.value })}>
                    {!models.some(m => m.alias === defaultModel) && <option value={defaultModel}>{defaultModel}</option>}
                    {models.map(m => <option key={m.alias} value={m.alias}>{m.alias} · {m.model}</option>)}
                  </select>
                </label>
                <span className="compose-hint">Enter 查看设置 · Shift + Enter 换行</span>
                <button className="compose-send" disabled={!ready} aria-label="查看任务设置" title="查看任务设置">
                  <ArrowUp size={19} />
                </button>
              </div>
            </div>
          </form>
        </div>
      </div>
      <WorkspaceStart panel={panel} onSettings={onSettings} onSearch={onSearch} />
    </>
  );
}
