import { useEffect, useRef, useState, type ReactNode } from "react";
import type { SettingsSection } from "./SettingsPage";
import {
  Boxes, Palette, ArrowLeft, ChevronDown, Compass, Folder, LayoutGrid, Maximize, Minimize,
  PanelRight, Puzzle, Search, Settings, X,
} from "lucide-react";

const preference = "rill.workspace.open";
const compact = window.matchMedia("(max-width: 1100px)");

function readPreference() {
  try { return localStorage.getItem(preference) !== "false"; }
  catch { return true; }
}

export function useWorkspace() {
  const [narrow, setNarrow] = useState(compact.matches);
  const [docked, setDocked] = useState(readPreference);
  const [sheet, setSheet] = useState(false);
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    const resize = () => {
      setNarrow(compact.matches);
      setSheet(false);
      setExpanded(false);
    };
    compact.addEventListener("change", resize);
    return () => compact.removeEventListener("change", resize);
  }, []);

  const open = narrow ? sheet : docked;
  function setOpen(value: boolean) {
    setExpanded(false);
    if (narrow) setSheet(value);
    else {
      setDocked(value);
      try { localStorage.setItem(preference, String(value)); } catch { /* session only */ }
    }
  }

  return {
    open, setOpen, expanded, setExpanded, floating: narrow || expanded,
    dismissOverlay() { setSheet(false); setExpanded(false); },
  };
}

type Workspace = ReturnType<typeof useWorkspace>;

export function WorkspaceToggle({ panel }: { panel: Workspace }) {
  return (
    <button className="btn-icon workspace-toggle" aria-label="切换工作区" aria-expanded={panel.open}
      title={panel.open ? "收起工作区" : "打开工作区"} onClick={() => panel.setOpen(!panel.open)}>
      <PanelRight size={18} />
    </button>
  );
}

export function WorkspacePanel({ panel, title, children }: {
  panel: Workspace;
  title: string;
  children: ReactNode;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const node = dialog.current;
    if (!node) return;
    node.showModal();
    return () => node.close();
  }, [panel.open, panel.floating]);

  if (!panel.open) return null;
  const content = <>
    <header className="spread">
      <span className="row"><Compass size={16} />{title}</span>
      <div className="row">
        <button className="btn-icon" aria-label={panel.expanded ? "恢复工作区" : "放大工作区"}
          title={panel.expanded ? "恢复工作区" : "放大工作区"}
          onClick={() => panel.setExpanded(!panel.expanded)}>
          {panel.expanded ? <Minimize size={16} /> : <Maximize size={16} />}
        </button>
        <button className="btn-icon" onClick={() => panel.setOpen(false)} aria-label="收起侧栏" title="收起侧栏">
          <X size={16} />
        </button>
      </div>
    </header>
    <div className="workspace-content">{children}</div>
  </>;

  if (!panel.floating) return <aside className="side-drawer" aria-label="工作区">{content}</aside>;
  return (
    <dialog ref={dialog} className={"workspace-sheet" + (panel.expanded ? " expanded" : "")}
      aria-label="工作区" onCancel={panel.dismissOverlay}
      onKeyDown={e => {
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") panel.dismissOverlay();
        else e.stopPropagation();
      }}
      onClick={e => { if (e.target === e.currentTarget) panel.dismissOverlay(); }}>
      <div className="side-drawer">{content}</div>
    </dialog>
  );
}

export function WorkspaceStart({ panel, onSearch, onSettings }: {
  panel: Workspace;
  onSearch: () => void;
  onSettings: (section: SettingsSection) => void;
}) {
  const picker = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<{ name: string; text: string } | null>(null);
  const [more, setMore] = useState(false);
  function openSettings(section: SettingsSection) {
    panel.dismissOverlay();
    onSettings(section);
  }
  async function preview(selected?: File) {
    if (!selected) return;
    const limit = 128 * 1024;
    try {
      const text = await selected.slice(0, limit).text();
      setFile({ name: selected.name, text: text.includes("\0") ? "仅支持文本文件预览"
        : (text || "空文件") + (selected.size > limit ? "\n… 仅显示前 128 KB" : "") });
    } catch {
      setFile({ name: selected.name, text: "无法读取此文件，请重新选择。" });
    }
  }

  const body = file ? <div className="workspace-preview">
    <button onClick={() => setFile(null)}><ArrowLeft size={15} />返回开始</button>
    <strong>{file.name}</strong>
    <pre>{file.text}</pre>
  </div> : (
    <div className="workspace-start">
      <Compass size={40} strokeWidth={1.5} aria-hidden="true" />
      <input hidden type="file" ref={picker} aria-label="选择本地文件" onChange={e => {
        void preview(e.target.files?.[0]);
        e.target.value = "";
      }} />
      <button onClick={() => picker.current?.click()}>
        <Folder size={18} color="var(--amber)" />
        <span>工作区文件<small>选择本地文本文件预览，不上传</small></span>
      </button>
      <button onClick={() => { panel.dismissOverlay(); onSearch(); }}>
        <Search size={18} />
        <span>搜索会话<small>查找并打开历史会话</small></span>
        <small>Ctrl K</small>
      </button>
      <button onClick={() => openSettings("extensions")}>
        <Puzzle size={18} />
        <span>插件与 MCP<small>查看本地扩展支持情况</small></span>
      </button>
      <button aria-expanded={more} onClick={() => setMore(!more)}>
        <LayoutGrid size={18} /><span>更多工具</span><ChevronDown size={14} />
      </button>
      {more && <div className="workspace-extra">
        <button onClick={() => openSettings("models")}><Boxes size={16} />模型</button>
        <button onClick={() => openSettings("colors")}><Palette size={16} />配色</button>
        <button onClick={() => openSettings("general")}><Settings size={16} />设置</button>
      </div>}
    </div>
  );
  return <WorkspacePanel panel={panel} title="开始">{body}</WorkspacePanel>;
}
