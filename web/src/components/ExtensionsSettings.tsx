import { useCallback, useEffect, useState } from "react";
import { BookOpen, FolderPlus, Package, RefreshCw, ShieldAlert, Trash2 } from "lucide-react";
import { api, ApiError } from "../api";
import type { ExtensionsListResponse } from "../types";

interface ExtensionsSettingsProps {
  mcpSdkInstalled?: boolean;
  onChanged: (message: string) => Promise<void>;
}

function sourceLabel(src: string) {
  if (src === "user") return "用户全局";
  if (src === "workspace") return "工作区";
  if (src.startsWith("plugin:")) return `插件 · ${src.slice(7)}`;
  return src;
}

function statusBadge(active: boolean, trusted: boolean, enabled: boolean, blockedReason: string) {
  if (active) return { text: "已生效", color: "var(--green)" };
  if (!trusted || blockedReason === "untrusted_workspace") return { text: "未信任（已拦截）", color: "var(--amber)" };
  if (!enabled || blockedReason === "disabled") return { text: "已停用", color: "var(--muted)" };
  return { text: blockedReason || "未生效", color: "var(--red)" };
}

export function ExtensionsSettings({ mcpSdkInstalled, onChanged }: ExtensionsSettingsProps) {
  const [data, setData] = useState<ExtensionsListResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [skillPath, setSkillPath] = useState("");
  const [pluginPath, setPluginPath] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const res = await api.listExtensions();
      setData(res);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const runAction = async (fn: () => Promise<void>, okMessage: string) => {
    setBusy(true);
    setError("");
    try {
      await fn();
      await load();
      await onChanged(okMessage);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const hasUntrusted =
    Boolean(data?.skills.some((s) => !s.trusted)) || Boolean(data?.plugins.some((p) => !p.trusted));

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <div className="spread wrap">
        <small>管理 `SKILL.md` 技能、声明式 Plugin 扩展包（v1）与工作区信任授权。</small>
        <button className="btn-edge" disabled={loading || busy} onClick={() => void load()}>
          <RefreshCw size={14} /> 刷新
        </button>
      </div>

      {error ? (
        <div className="box" style={{ borderColor: "var(--red)", color: "var(--red)", fontSize: 13 }}>
          {error}
        </div>
      ) : null}

      {hasUntrusted && data ? (
        <div className="box spread wrap" style={{ borderColor: "var(--amber)", gap: 10 }}>
          <div className="row" style={{ gap: 8 }}>
            <ShieldAlert size={16} style={{ color: "var(--amber)", flexShrink: 0 }} />
            <small>
              检测到当前工作区 <span className="mono">{data.workspace}</span> 存在未授权的 Skill 或 Plugin，已默认拦截。
            </small>
          </div>
          <button
            className="btn-edge"
            disabled={busy}
            onClick={() =>
              void runAction(async () => {
                await api.grantTrust(data.workspace, "Authorized skills & plugins from Workbench");
              }, "已授权当前工作区扩展权限")
            }
          >
            信任当前工作区
          </button>
        </div>
      ) : null}

      {/* Skills */}
      <div className="box" style={{ display: "flex", flexDirection: "column", gap: 10 }}>
        <div className="spread wrap">
          <div className="row" style={{ gap: 6 }}>
            <BookOpen size={15} />
            <strong>Skills（`SKILL.md` 渐进式加载）</strong>
          </div>
          <span className="tag mono">
            {data ? `${data.skills.filter((s) => s.active).length}/${data.skills.length} 生效` : "—"}
          </span>
        </div>

        {loading && !data ? (
          <small>正在扫描 Skills…</small>
        ) : data && data.skills.length === 0 ? (
          <small>尚未发现 Skill。可在 `~/.rill/skills/&lt;name&gt;/SKILL.md` 创建，或从本地目录安装。</small>
        ) : (
          <div style={{ display: "grid", gap: 8 }}>
            {data?.skills.map((sk) => {
              const badge = statusBadge(sk.active, sk.trusted, sk.enabled, sk.blocked_reason);
              return (
                <div
                  key={`${sk.source}:${sk.name}`}
                  className="spread wrap"
                  style={{
                    padding: "9px 11px",
                    borderRadius: "var(--control-radius)",
                    background: "var(--card-2)",
                    gap: 8,
                  }}
                >
                  <div style={{ display: "flex", flexDirection: "column", gap: 3, minWidth: 0, flex: 1 }}>
                    <div className="row wrap" style={{ gap: 6 }}>
                      <strong className="mono">{sk.name}</strong>
                      <span className="tag">{sourceLabel(sk.source)}</span>
                      <span className="tag" style={{ color: badge.color }}>{badge.text}</span>
                    </div>
                    {sk.description ? <small>{sk.description}</small> : null}
                    <small className="mono muted" style={{ overflowWrap: "anywhere" }}>{sk.skill_file}</small>
                  </div>
                  <div className="row" style={{ gap: 6 }}>
                    <button
                      className="btn-edge"
                      disabled={busy}
                      onClick={() =>
                        void runAction(async () => {
                          await api.toggleSkill(sk.name, !sk.enabled);
                        }, sk.enabled ? `已停用 Skill ${sk.name}` : `已启用 Skill ${sk.name}`)
                      }
                    >
                      {sk.enabled ? "停用" : "启用"}
                    </button>
                    {sk.source === "user" ? (
                      <button
                        className="btn-icon"
                        title="卸载用户 Skill"
                        disabled={busy}
                        onClick={() =>
                          void runAction(async () => {
                            await api.removeSkill(sk.name);
                          }, `已移除 Skill ${sk.name}`)
                        }
                      >
                        <Trash2 size={14} />
                      </button>
                    ) : null}
                  </div>
                </div>
              );
            })}
          </div>
        )}

        <form
          className="row wrap"
          style={{ gap: 8, marginTop: 4 }}
          onSubmit={(e) => {
            e.preventDefault();
            if (!skillPath.trim()) return;
            void runAction(async () => {
              await api.installSkill(skillPath.trim(), true);
              setSkillPath("");
            }, "已安装本地 Skill");
          }}
        >
          <input
            className="field-input"
            style={{ flex: 1, minWidth: 220 }}
            placeholder="从本地含 SKILL.md 的目录安装到 ~/.rill/skills"
            value={skillPath}
            onChange={(e) => setSkillPath(e.target.value)}
          />
          <button className="btn-edge" type="submit" disabled={busy || !skillPath.trim()}>
            <FolderPlus size={14} /> 安装 Skill
          </button>
        </form>
      </div>

      {/* Declarative Plugins v1 */}
      <div className="box" style={{ display: "flex", flexDirection: "column", gap: 10 }}>
        <div className="spread wrap">
          <div className="row" style={{ gap: 6 }}>
            <Package size={15} />
            <strong>声明式插件（Plugins v1）</strong>
          </div>
          <span className="tag mono">
            {data ? `${data.plugins.filter((p) => p.active).length}/${data.plugins.length} 生效` : "—"}
          </span>
        </div>

        {loading && !data ? (
          <small>正在扫描插件…</small>
        ) : data && data.plugins.length === 0 ? (
          <small>尚未安装声明式插件。插件目录需包含 `plugin.json`（仅声明 `skills`、`rules`、`mcp_servers`，不执行脚本）。</small>
        ) : (
          <div style={{ display: "grid", gap: 8 }}>
            {data?.plugins.map((pl) => {
              const badge = statusBadge(pl.active, pl.trusted, pl.enabled, pl.blocked_reason);
              return (
                <div
                  key={`${pl.source}:${pl.name}`}
                  className="spread wrap"
                  style={{
                    padding: "9px 11px",
                    borderRadius: "var(--control-radius)",
                    background: "var(--card-2)",
                    gap: 8,
                  }}
                >
                  <div style={{ display: "flex", flexDirection: "column", gap: 3, minWidth: 0, flex: 1 }}>
                    <div className="row wrap" style={{ gap: 6 }}>
                      <strong className="mono">{pl.name}</strong>
                      <span className="tag mono">v{pl.version}</span>
                      <span className="tag">{sourceLabel(pl.source)}</span>
                      <span className="tag" style={{ color: badge.color }}>{badge.text}</span>
                    </div>
                    {pl.description ? <small>{pl.description}</small> : null}
                    <small className="mono muted">
                      skills={pl.skills_dirs.length} · rules={pl.rule_files.length} · mcp={pl.mcp_server_names.length}
                    </small>
                    {pl.errors.length > 0 ? (
                      <small style={{ color: "var(--red)" }}>{pl.errors.join("; ")}</small>
                    ) : null}
                  </div>
                  <div className="row" style={{ gap: 6 }}>
                    <button
                      className="btn-edge"
                      disabled={busy}
                      onClick={() =>
                        void runAction(async () => {
                          await api.togglePlugin(pl.name, !pl.enabled);
                        }, pl.enabled ? `已停用插件 ${pl.name}` : `已启用插件 ${pl.name}`)
                      }
                    >
                      {pl.enabled ? "停用" : "启用"}
                    </button>
                    {pl.source === "user" ? (
                      <button
                        className="btn-icon"
                        title="卸载用户插件"
                        disabled={busy}
                        onClick={() =>
                          void runAction(async () => {
                            await api.removePlugin(pl.name);
                          }, `已移除插件 ${pl.name}`)
                        }
                      >
                        <Trash2 size={14} />
                      </button>
                    ) : null}
                  </div>
                </div>
              );
            })}
          </div>
        )}

        <form
          className="row wrap"
          style={{ gap: 8, marginTop: 4 }}
          onSubmit={(e) => {
            e.preventDefault();
            if (!pluginPath.trim()) return;
            void runAction(async () => {
              await api.installPlugin(pluginPath.trim(), true);
              setPluginPath("");
            }, "已安装本地声明式插件");
          }}
        >
          <input
            className="field-input"
            style={{ flex: 1, minWidth: 220 }}
            placeholder="从本地含 plugin.json 的目录安装到 ~/.rill/plugins"
            value={pluginPath}
            onChange={(e) => setPluginPath(e.target.value)}
          />
          <button className="btn-edge" type="submit" disabled={busy || !pluginPath.trim()}>
            <FolderPlus size={14} /> 安装插件
          </button>
        </form>
      </div>

      {/* MCP SDK status (runtime lands in PR #13) */}
      <div className="box extension-info">
        <div className="spread">
          <strong>MCP SDK（可选依赖）</strong>
          <span>{mcpSdkInstalled == null ? "暂无检测结果" : mcpSdkInstalled ? "已安装" : "未安装"}</span>
        </div>
        <small>
          声明式插件中的 `mcp_servers` 清单已支持校验与展示；MCP 工具运行时连接将在下一阶段（PR #13）接入。
        </small>
      </div>
    </div>
  );
}
