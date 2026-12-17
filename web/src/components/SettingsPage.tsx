import { useEffect, useRef, useState } from "react";
import { ModelSettings } from "./ModelSettings";
import { ColorPreferences } from "./ColorPreferences";
import { Boxes, SlidersHorizontal, Palette, Puzzle, Settings, X, KeyRound, Monitor, Moon, Sun, Server, Wallet, ShieldCheck } from "lucide-react";
import { BudgetSettings, RecoverySettings, WorkerSettings } from "./ServiceSettings";
import type {
  DoctorResponse,
  ModelProfilePublic,
  ResolvedConfigResponse,
  UiPrefs,
} from "../types";

const sections = [
  ["general", "通用设置", Settings],
  ["colors", "自定义配色", Palette],
  ["models", "模型管理", Boxes],
  ["worker", "后台服务", Server],
  ["budget", "预算与费用", Wallet],
  ["recovery", "执行与恢复策略", ShieldCheck],
  ["extensions", "插件与 MCP", Puzzle],
  ["config", "配置与访问", SlidersHorizontal],
] as const;

export type SettingsSection = typeof sections[number][0];

interface SettingsPageProps {
  initialSection: SettingsSection;
  onClose: () => void;
  doctor: DoctorResponse | null;
  toast: string;
  prefs: UiPrefs;
  onChangePrefs: (patch: Partial<UiPrefs>) => void;
  models: ModelProfilePublic[];
  defaultModel: string;
  config: ResolvedConfigResponse | null;
  onModelsChanged: (message: string) => Promise<void>;
  onUpdateConfig: (key: string, value: unknown) => Promise<void>;
  onOpenAuth: () => void;
  onToast?: (message: string) => void;
}

export function SettingsPage({
  initialSection, onClose, doctor, toast,
  prefs,
  onChangePrefs,
  models,
  defaultModel,
  config,
  onModelsChanged,
  onUpdateConfig,
  onOpenAuth,
  onToast,
}: SettingsPageProps) {
  const notify = (message: string) => {
    if (onToast) onToast(message);
  };
  const [section, setSection] = useState<SettingsSection>(initialSection);
  const dialog = useRef<HTMLDialogElement>(null);
  const content = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);
  useEffect(() => { content.current?.scrollTo(0, 0); }, [section]);
  const sdk = doctor?.extras?.mcp_sdk;

  return (
    <dialog ref={dialog} className="settings-window" data-section={section} aria-label="设置" onCancel={onClose}
      onClick={e => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="settings-inner">
        <header className="spread">
          <h2>设置</h2>
          <button className="btn-icon" aria-label="关闭设置" onClick={onClose}><X size={18} /></button>
        </header>
        <div className="settings-body">
          <nav aria-label="设置分类">
            {sections.map(([id, label, Icon]) => (
              <button key={id} aria-current={section === id} onClick={() => setSection(id)}>
                <Icon size={16} />{label}
              </button>
            ))}
          </nav>
          <div className="settings-content" ref={content}>
            <h2>{sections.find(([id]) => id === section)?.[1]}</h2>
            {section === "extensions" && (
              <div className="box extension-info">
                <div>
                  <div className="spread"><strong>MCP SDK</strong>
                    <span>{sdk == null ? "暂无检测结果" : sdk ? "已安装" : "未安装"}</span>
                  </div>
                  <small>此处仅显示本地依赖检测结果，暂不支持连接或管理 MCP 服务。</small>
                </div>
                <div>
                  <strong>插件管理</strong>
                  <small>当前版本尚未提供插件列表、安装或启停功能。</small>
                </div>
              </div>
            )}
            {section === "colors" && <ColorPreferences prefs={prefs} onChange={onChangePrefs} />}
            <section hidden={section !== "general"}>
              <div className="box" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
                <div className="spread wrap">
                  <div>
                    <div>主题</div>
                    <small>切换后立即生效</small>
                  </div>
                  <div className="theme-options">
                    {(
                      [
                        ["light", "浅色", Sun],
                        ["dark", "深色", Moon],
                        ["system", "跟随系统", Monitor],
                      ] as const
                    ).map(([id, label, Icon]) => (
                      <button
                        key={id}
                        aria-pressed={prefs.theme === id}
                        onClick={() => onChangePrefs({ theme: id })}
                      >
                        <Icon size={14} />
                        <span>{label}</span>
                      </button>
                    ))}
                  </div>
                </div>


                <div className="spread wrap">
                  <div>
                    <div>内容字号</div>
                    <small>用于主会话流、活动时间线与事件视图</small>
                  </div>
                  <select
                    className="field-select"
                    style={{ width: 120 }}
                    aria-label="内容字号" value={prefs.fontSize}
                    onChange={(e) => onChangePrefs({ fontSize: Number(e.target.value) })}
                  >
                    {[13, 14, 15, 16, 18, 20].map((sz) => (
                      <option key={sz} value={sz}>
                        {sz} px
                      </option>
                    ))}
                  </select>
                </div>

                <div className="spread wrap">
                  <div>
                    <div>精简时间线</div>
                    <small>隐藏活动记录中的 JSON 详情载荷</small>
                  </div>
                  <input
                    type="checkbox"
                    aria-label="精简时间线" checked={prefs.compact}
                    onChange={(e) => onChangePrefs({ compact: e.target.checked })}
                  />
                </div>

                <div className="spread wrap">
                  <div>
                    <div>动效开关</div>
                    <small>启用菜单和按钮的切换过渡</small>
                  </div>
                  <input
                    type="checkbox"
                    aria-label="动效开关" checked={prefs.motion}
                    onChange={(e) => onChangePrefs({ motion: e.target.checked })}
                  />
                </div>
              </div>

            </section>
            <section hidden={section !== "models"}>
              <ModelSettings models={models} defaultModel={defaultModel} onChanged={onModelsChanged} />
            </section>
            <section hidden={section !== "worker"}>
              {section === "worker" && <WorkerSettings onToast={notify} />}
            </section>
            <section hidden={section !== "budget"}>
              {section === "budget" && <BudgetSettings onToast={notify} />}
            </section>
            <section hidden={section !== "recovery"}>
              {section === "recovery" && <RecoverySettings onToast={notify} />}
            </section>
            <section hidden={section !== "config"}>
                      <button className="btn-edge" onClick={onOpenAuth}>
                        <KeyRound size={14} /> 访问令牌设置
                      </button>
              {config ? (
                <div className="box" style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                  <div className="spread wrap">
                    <h2>统一配置与来源追踪（Provenance）</h2>
                    <span className="tag" style={{ color: config.workspace_trusted ? "var(--green)" : "var(--amber)" }}>
                      workspace_trusted: {String(config.workspace_trusted)}
                    </span>
                  </div>
                  {config.blocked_workspace_keys.length > 0 ? (
                    <small style={{ color: "var(--amber)" }}>
                      已拦截未信任工作区敏感键：{config.blocked_workspace_keys.join(", ")}
                    </small>
                  ) : null}
                  <div style={{ display: "grid", gap: 6 }}>
                    {Object.entries(config.values)
                      .sort(([a], [b]) => a.localeCompare(b))
                      .map(([k, v]) => (
                        <div
                          key={k}
                          className="spread wrap"
                          style={{
                            padding: "8px 10px",
                            borderRadius: "var(--control-radius)",
                            background: "var(--card-2)",
                            fontSize: 13,
                          }}
                        >
                          <div className="row">
                            <strong className="mono">{k}</strong>
                            <span className="tag mono">{config.sources[k] || "default"}</span>
                          </div>
                          <div className="row">
                            <span className="mono">{String(v)}</span>
                            {k === "max_turns" ? (
                              <button
                                className="btn-edge"
                                style={{ padding: "3px 8px", fontSize: 12 }}
                                onClick={() => {
                                  const raw = window.prompt("输入新的全局默认 max_turns：", String(v));
                                  if (raw && raw.trim()) void onUpdateConfig(k, Number(raw));
                                }}
                              >
                                修改
                              </button>
                            ) : null}
                          </div>
                        </div>
                      ))}
                  </div>
                </div>
              ) : null}
            </section>
          </div>
        </div>
        {toast && <div className="toast" role="status">{toast}</div>}
      </div>
    </dialog>
  );
}
