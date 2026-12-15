import { useState, type FormEvent } from "react";
import { ColorPreferences } from "./ColorPreferences";
import { KeyRound, Monitor, Moon, Plus, Star, Sun, Trash2 } from "lucide-react";
import type {
  AddModelInput,
  ModelProfilePublic,
  ResolvedConfigResponse,
  UiPrefs,
} from "../types";

interface SettingsPageProps {
  prefs: UiPrefs;
  onChangePrefs: (patch: Partial<UiPrefs>) => void;
  models: ModelProfilePublic[];
  defaultModel: string;
  config: ResolvedConfigResponse | null;
  onAddModel: (payload: AddModelInput) => Promise<void>;
  onRemoveModel: (alias: string) => Promise<void>;
  onSetDefaultModel: (alias: string) => Promise<void>;
  onUpdateConfig: (key: string, value: unknown) => Promise<void>;
  onOpenAuth: () => void;
}

export function SettingsPage({
  prefs,
  onChangePrefs,
  models,
  defaultModel,
  config,
  onAddModel,
  onRemoveModel,
  onSetDefaultModel,
  onUpdateConfig,
  onOpenAuth,
}: SettingsPageProps) {
  const [alias, setAlias] = useState("");
  const [modelId, setModelId] = useState("");
  const [apiBase, setApiBase] = useState("http://127.0.0.1:11434/v1");
  const [protocol, setProtocol] = useState("openai-chat");
  const [apiKeyEnv, setApiKeyEnv] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [pricingMode, setPricingMode] = useState<"free" | "priced" | "unknown">("free");
  const [inPrice, setInPrice] = useState("0.50");
  const [outPrice, setOutPrice] = useState("1.50");
  const [maxConc, setMaxConc] = useState("2");
  const [setAsDefault, setSetAsDefault] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const handleAddModel = async (e: FormEvent) => {
    e.preventDefault();
    setErr("");
    setBusy(true);
    try {
      const payload: AddModelInput = {
        alias: alias.trim(),
        model: modelId.trim(),
        api_base: apiBase.trim(),
        protocol,
        api_key_env: apiKeyEnv.trim() || undefined,
        api_key: apiKey.trim() || undefined,
        free: pricingMode === "free",
        max_concurrency: Math.max(1, Number(maxConc) || 1),
        set_as_default: setAsDefault,
      };
      if (pricingMode === "priced") {
        payload.input_price_per_1m = Number(inPrice);
        payload.output_price_per_1m = Number(outPrice);
      }
      await onAddModel(payload);
      setAlias("");
      setModelId("");
      setApiKey("");
    } catch (e2) {
      setErr(e2 instanceof Error ? e2.message : String(e2));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div style={{ maxWidth: 920, margin: "0 auto", display: "flex", flexDirection: "column", gap: 18 }}>
      <div className="spread wrap">
        <div>
          <h1>设置与自定义模型</h1>
          <small>管理 Workbench 外观、自定义大模型注册表（绝不回传明文密钥）与全局配置</small>
        </div>
        <button className="btn-edge" onClick={onOpenAuth}>
          <KeyRound size={14} />
          <span>访问令牌设置</span>
        </button>
      </div>

      {/* Appearance */}
      <div className="box" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <h2>外观与交互</h2>
        <div className="spread wrap">
          <div>
            <div>主题</div>
            <small>切换后立即生效</small>
          </div>
          <div className="row wrap">
            {(
              [
                ["light", "浅色", Sun],
                ["dark", "深色", Moon],
                ["system", "跟随系统", Monitor],
              ] as const
            ).map(([id, label, Icon]) => (
              <button
                key={id}
                className={prefs.theme === id ? "btn-primary" : "btn-edge"}
                onClick={() => onChangePrefs({ theme: id })}
              >
                <Icon size={14} />
                <span>{label}</span>
              </button>
            ))}
          </div>
        </div>

        <ColorPreferences prefs={prefs} onChange={onChangePrefs} />

        <div className="spread wrap">
          <div>
            <div>内容字号</div>
            <small>用于主会话流、活动时间线与事件视图</small>
          </div>
          <select
            className="field-select"
            style={{ width: 120 }}
            value={prefs.fontSize}
            onChange={(e) => onChangePrefs({ fontSize: Number(e.target.value) })}
          >
            {[13, 14, 15, 16, 18].map((sz) => (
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
            checked={prefs.compact}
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
            checked={prefs.motion}
            onChange={(e) => onChangePrefs({ motion: e.target.checked })}
          />
        </div>
      </div>

      {/* Custom Models Registry */}
      <div className="box" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
        <h2>模型注册表（默认：{defaultModel}）</h2>
        <div style={{ display: "grid", gap: 8 }}>
          {models.map((m) => (
            <div
              key={m.alias}
              className="spread wrap"
              style={{
                padding: "10px 12px",
                borderRadius: "var(--control-radius)",
                background: "var(--card-2)",
                border: "1px solid var(--border)",
              }}
            >
              <div>
                <div className="row wrap">
                  <strong className="mono">{m.alias}</strong>
                  <span className="tag mono">{m.model}</span>
                  <span className="tag">{m.protocol}</span>
                  <span className="tag">{m.pricing_status}</span>
                  <span className="tag">conc≤{m.max_concurrency}</span>
                  {m.default ? (
                    <span className="tag" style={{ color: "var(--green)" }}>
                      ★ 默认
                    </span>
                  ) : null}
                </div>
                <small className="mono">
                  {m.api_base} · source={m.source} · key={m.key_configured ? "configured" : "missing"}
                </small>
              </div>
              <div className="row">
                {!m.default ? (
                  <button className="btn-edge" onClick={() => void onSetDefaultModel(m.alias)}>
                    <Star size={13} />
                    <span>设为默认</span>
                  </button>
                ) : null}
                {m.source === "user" ? (
                  <button className="btn-danger" onClick={() => void onRemoveModel(m.alias)}>
                    <Trash2 size={13} />
                    <span>删除</span>
                  </button>
                ) : null}
              </div>
            </div>
          ))}
        </div>

        <hr />
        <form onSubmit={handleAddModel} style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          <h3>添加自定义模型（OpenAI 兼容 / Anthropic / Ollama）</h3>
          <div className="form-grid">
            <label className="field-label">
              别名（alias）
              <input
                className="field-input mono"
                required
                placeholder="例如：my-qwen 或 ollama-coder"
                value={alias}
                onChange={(e) => setAlias(e.target.value)}
              />
            </label>
            <label className="field-label">
              模型 ID（model）
              <input
                className="field-input mono"
                required
                placeholder="例如：qwen3-coder-plus"
                value={modelId}
                onChange={(e) => setModelId(e.target.value)}
              />
            </label>
            <label className="field-label">
              API Base URL
              <input
                className="field-input mono"
                required
                value={apiBase}
                onChange={(e) => setApiBase(e.target.value)}
              />
            </label>
            <label className="field-label">
              协议与并发上限
              <div className="row">
                <select className="field-select" value={protocol} onChange={(e) => setProtocol(e.target.value)}>
                  <option value="openai-chat">openai-chat</option>
                  <option value="openai-responses">openai-responses</option>
                  <option value="anthropic">anthropic</option>
                </select>
                <input
                  className="field-input mono"
                  type="number"
                  min={1}
                  style={{ width: 90 }}
                  value={maxConc}
                  onChange={(e) => setMaxConc(e.target.value)}
                />
              </div>
            </label>
            <label className="field-label">
              环境变量名（可选）
              <input
                className="field-input mono"
                placeholder="如 DASHSCOPE_API_KEY"
                value={apiKeyEnv}
                onChange={(e) => setApiKeyEnv(e.target.value)}
              />
            </label>
            <label className="field-label">
              直接写入用户凭据库（可选，保存在 ~/.rill/credentials.json）
              <input
                className="field-input mono"
                type="password"
                placeholder="留空则使用环境变量或无密钥本地模型"
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
              />
            </label>
          </div>

          <div className="row wrap" style={{ gap: 14 }}>
            <label className="field-label" style={{ width: 170 }}>
              定价状态（4 态定价）
              <select
                className="field-select"
                value={pricingMode}
                onChange={(e) => setPricingMode(e.target.value as "free" | "priced" | "unknown")}
              >
                <option value="free">free（免费/本地模型）</option>
                <option value="priced">complete（输入+输出定价）</option>
                <option value="unknown">unknown（未知价格）</option>
              </select>
            </label>
            {pricingMode === "priced" ? (
              <>
                <label className="field-label" style={{ width: 150 }}>
                  Input $/1M tokens
                  <input
                    className="field-input mono"
                    type="number"
                    min={0}
                    step="0.01"
                    value={inPrice}
                    onChange={(e) => setInPrice(e.target.value)}
                  />
                </label>
                <label className="field-label" style={{ width: 150 }}>
                  Output $/1M tokens
                  <input
                    className="field-input mono"
                    type="number"
                    min={0}
                    step="0.01"
                    value={outPrice}
                    onChange={(e) => setOutPrice(e.target.value)}
                  />
                </label>
              </>
            ) : null}
            <label className="row" style={{ marginTop: 14, cursor: "pointer" }}>
              <input
                type="checkbox"
                checked={setAsDefault}
                onChange={(e) => setSetAsDefault(e.target.checked)}
              />
              <span>设为默认模型</span>
            </label>
          </div>

          {err ? <div style={{ color: "var(--red)", fontSize: 13 }}>{err}</div> : null}

          <div>
            <button type="submit" className="btn-primary" disabled={busy}>
              <Plus size={14} />
              <span>{busy ? "保存中…" : "添加自定义模型"}</span>
            </button>
          </div>
        </form>
      </div>

      {/* Unified Config Provenance */}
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
    </div>
  );
}
