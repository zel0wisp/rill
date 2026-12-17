import { useCallback, useEffect, useRef, useState } from "react";
import { BookOpen, FolderPlus, Package, RefreshCw, ShieldAlert, Trash2 } from "lucide-react";
import { api, ApiError } from "../api";
import type { ExtensionTrustScope, ExtensionsListResponse } from "../types";

interface ExtensionsSettingsProps {
  /** Workspace selected by the current task/new-chat context; never the server cwd. */
  initialWorkspace: string;
  mcpSdkInstalled?: boolean;
  onChanged: (message: string) => Promise<void>;
}

function sourceLabel(src: string) {
  if (src === "user") return "用户全局（最高优先级）";
  if (src === "workspace") return "工作区（已信任时高于插件）";
  if (src.startsWith("plugin:")) return `插件 · ${src.slice(7)}`;
  return src;
}

function statusBadge(active: boolean, trusted: boolean, enabled: boolean, blockedReason: string) {
  if (active) return { text: "已生效", color: "var(--green)" };
  if (!trusted || blockedReason === "untrusted_workspace") return { text: "未信任（已拦截）", color: "var(--amber)" };
  if (!enabled || blockedReason === "disabled") return { text: "已停用", color: "var(--muted)" };
  return { text: blockedReason || "未生效", color: "var(--red)" };
}

function trustScopeLabel(scope: string) {
  if (scope === "skills") return "Skills";
  if (scope === "plugins") return "Plugins";
  return scope;
}

export function ExtensionsSettings({ initialWorkspace, mcpSdkInstalled, onChanged }: ExtensionsSettingsProps) {
  const [workspace, setWorkspace] = useState(initialWorkspace);
  const requestId = useRef(0);
  const [data, setData] = useState<ExtensionsListResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [skillPath, setSkillPath] = useState("");
  const [pluginPath, setPluginPath] = useState("");
  const [selectedTrust, setSelectedTrust] = useState<ExtensionTrustScope[]>([]);

  useEffect(() => {
    setWorkspace(initialWorkspace);
  }, [initialWorkspace]);

  const load = useCallback(async () => {
    const id = ++requestId.current;
    const target = workspace.trim();
    if (!target) {
      setData(null);
      setLoading(false);
      return;
    }
    setLoading(true);
    setError("");
    try {
      const res = await api.listExtensions(target);
      if (id === requestId.current) setData(res);
    } catch (err) {
      if (id === requestId.current) {
        setData(null);
        setError(err instanceof ApiError ? err.message : String(err));
      }
    } finally {
      if (id === requestId.current) setLoading(false);
    }
  }, [workspace]);

  useEffect(() => {
    setData(null);
    setSelectedTrust([]);
    setError("");
    const timer = setTimeout(() => void load(), 200);
    return () => {
      clearTimeout(timer);
      requestId.current++;
    };
  }, [load]);

  const runAction = async (fn: () => Promise<boolean | void>, okMessage: string) => {
    const id = requestId.current;
    setBusy(true);
    setError("");
    try {
      const result = await fn();
      if (id !== requestId.current) return;
      await load();
      if (result !== false) await onChanged(okMessage);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const installWithConfirm = async (kind: "skill" | "plugin", sourcePath: string) => {
    if (!data) return false;
    const install = (overwrite: boolean) =>
      kind === "skill"
        ? api.installSkill(sourcePath, overwrite, data.workspace)
        : api.installPlugin(sourcePath, overwrite, data.workspace);
    try {
      await install(false);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        const ok = window.confirm(
          `同名的 ${kind === "skill" ? "Skill" : "Plugin"} 已存在。是否用 ${sourcePath} 替换？`,
        );
        if (!ok) return false;
        await install(true);
      } else {
        throw err;
      }
    }
    return true;
  };

  const toggleTrustScope = (scope: ExtensionTrustScope) => {
    setSelectedTrust((current) =>
      current.includes(scope) ? current.filter((item) => item !== scope) : [...current, scope],
    );
  };

  const hasUntrusted =
    Boolean(data?.skills.some((s) => !s.trusted)) || Boolean(data?.plugins.some((p) => !p.trusted));
  const trustedScopes = data?.trusted_scopes ?? [];

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <div className="spread wrap">
        <small>管理 `SKILL.md` 技能、声明式 Plugin 扩展包（v1）与工作区信任授权。</small>
        <button className="btn-edge" disabled={loading || busy || !workspace.trim()} onClick={() => void load()}>
          <RefreshCw size={14} /> 刷新
        </button>
      </div>

      <div className="box" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <strong>当前管理工作区</strong>
        <input
          className="field-input mono"
          value={workspace}
          disabled={busy}
          onChange={(e) => {
            requestId.current++;
            setData(null);
            setWorkspace(e.target.value);
          }}
          placeholder="输入目标工作区路径（不会默认使用服务启动目录）"
        />
        <small>列表、安装、启停与信任操作都使用上面这个工作区。</small>
      </div>

      {error ? (
        <div className="box" style={{ borderColor: "var(--red)", color: "var(--red)", fontSize: 13 }}>
          {error}
        </div>
      ) : null}

      {!workspace.trim() ? (
        <div className="box"><small>请先选择或输入工作区，再管理扩展。</small></div>
      ) : null}

      {data ? (
        <div className="box" style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          <div className="spread wrap">
            <strong>工作区信任（按范围授权）</strong>
            <span className="tag mono">{data.workspace}</span>
          </div>
          <div className="row wrap" style={{ gap: 8 }}>
            {trustedScopes.length === 0 ? <small>当前未授权任何扩展范围。</small> : null}
            {trustedScopes.map((scope) => (
              <span key={scope} className="tag">
                {trustScopeLabel(scope)}
                <button
                  className="btn-icon"
                  title={`撤销 ${trustScopeLabel(scope)} 信任`}
                  disabled={busy}
                  onClick={() =>
                    void runAction(async () => {
                      await api.revokeExtensionTrust(data.workspace, scope);
                    }, `已撤销 ${trustScopeLabel(scope)} 信任`)
                  }
                >
                  ×
                </button>
              </span>
            ))}
          </div>
          <div className="row wrap" style={{ gap: 10 }}>
            {(["skills", "plugins"] as ExtensionTrustScope[]).map((scope) => (
              <label key={scope} className="row" style={{ gap: 6, cursor: "pointer" }}>
                <input
                  type="checkbox"
                  checked={selectedTrust.includes(scope)}
                  onChange={() => toggleTrustScope(scope)}
                />
                <span>{trustScopeLabel(scope)}</span>
              </label>
            ))}
            <button
              className="btn-edge"
              disabled={busy || selectedTrust.length === 0}
              onClick={() =>
                void runAction(async () => {
                  await api.grantExtensionTrust(
                    data.workspace,
                    selectedTrust,
                    "Authorized selected extension scopes from Workbench",
                  );
                  setSelectedTrust([]);
                }, "已授权所选扩展范围（不会改动其他范围的授权）")
              }
            >
              授权所选范围
            </button>
          </div>
          <small>只授予明确勾选的 Skills / Plugins 范围；不会隐式授予 config、models 或 mcp 权限。</small>
          {hasUntrusted ? (
            <div className="row wrap" style={{ borderColor: "var(--amber)", gap: 8 }}>
              <ShieldAlert size={16} style={{ color: "var(--amber)", flexShrink: 0 }} />
              <small>检测到当前工作区存在未授权的 Skill 或 Plugin，已默认拦截。</small>
            </div>
          ) : null}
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
                    {sk.conflicts && sk.conflicts.length > 0 ? (
                      <small style={{ color: "var(--amber)" }}>
                        同名冲突：{sk.conflicts.map((c) => `${sourceLabel(c.source)}${c.trusted ? "" : "（未信任）"}`).join("、")}；当前生效版本为 {sourceLabel(sk.source)}。
                      </small>
                    ) : null}
                  </div>
                  <div className="row" style={{ gap: 6 }}>
                    <button
                      className="btn-edge"
                      disabled={busy}
                      onClick={() =>
                        void runAction(async () => {
                          await api.toggleSkill(sk.name, !sk.enabled, data.workspace);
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
                            await api.removeSkill(sk.name, data.workspace);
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
            if (!skillPath.trim() || !data) return;
            void runAction(async () => {
              const installed = await installWithConfirm("skill", skillPath.trim());
              if (installed) setSkillPath("");
              return installed;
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
          <button className="btn-edge" type="submit" disabled={busy || !skillPath.trim() || !data}>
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
                    {pl.mcp_server_names.length > 0 ? (
                      <small className="muted">
                        MCP 声明 {pl.mcp_server_names.length} · 已启用{" "}
                        {Object.values(pl.mcp_server_states ?? {}).filter((state) => state.enabled).length} ·
                        可调用 0（本轮仅声明，不代表已连接）
                      </small>
                    ) : null}
                    {pl.conflicts && pl.conflicts.length > 0 ? (
                      <small style={{ color: "var(--amber)" }}>
                        同名冲突：{pl.conflicts.map((c) => sourceLabel(c.source)).join("、")}；当前生效版本为 {sourceLabel(pl.source)}。
                      </small>
                    ) : null}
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
                          await api.togglePlugin(pl.name, !pl.enabled, data.workspace);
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
                            await api.removePlugin(pl.name, data.workspace);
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
            if (!pluginPath.trim() || !data) return;
            void runAction(async () => {
              const installed = await installWithConfirm("plugin", pluginPath.trim());
              if (installed) setPluginPath("");
              return installed;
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
          <button className="btn-edge" type="submit" disabled={busy || !pluginPath.trim() || !data}>
            <FolderPlus size={14} /> 安装插件
          </button>
        </form>
      </div>

      {/* MCP: declared / enabled / callable are deliberately separate. */}
      <div className="box extension-info">
        <div className="spread">
          <strong>MCP（声明式元数据）</strong>
          <span>
            {mcpSdkInstalled == null ? "SDK 状态暂无" : mcpSdkInstalled ? "SDK 已安装" : "SDK 未安装"}
          </span>
        </div>
        <small>
          已声明 {data?.mcp?.declared_count ?? 0} · 已启用 {data?.mcp?.enabled_count ?? 0} ·
          可调用 {data?.mcp?.callable_count ?? 0}。本轮只提供声明式元数据，未实现 MCP Runtime，因此“已声明/已启用”不等于“可调用”。
        </small>
      </div>
    </div>
  );
}
