import { useEffect, useRef, useState } from "react";
import { Check, ChevronDown, CircleAlert, Gauge, Pencil, Plus, RefreshCw, Search, Star, Trash2, X } from "lucide-react";
import { api } from "../api";
import type { AddModelInput, ModelProfilePublic, ProviderCheck } from "../types";
import "./model-settings.css";

interface Props {
  models: ModelProfilePublic[];
  defaultModel: string;
  onChanged: (message: string) => Promise<void>;
}

function draftFor(m?: ModelProfilePublic) {
  const prices = m?.pricing_per_1m;
  return {
    alias: m?.alias || "", apiBase: m?.api_base ?? "", model: m?.model || "",
    protocol: m?.protocol ?? "openai-chat", key: "", env: m?.api_key_env || "",
    clear: false, concurrency: String(m?.max_concurrency ?? 2),
    pricing: m?.pricing_status ?? "unknown", input: String(prices?.input ?? ""),
    cached: String(prices?.cached_input ?? ""), output: String(prices?.output ?? ""),
    makeDefault: false,
  };
}

type Draft = ReturnType<typeof draftFor>;
const clean = (base: string) => base.trim().replace(/\/+$/, "");
const priceLabel: Record<string, string> = { free: "免费", complete: "按量计费", partial: "价格不完整", unknown: "未定价" };

export function ModelSettings({ models, defaultModel, onChanged }: Props) {
  const [selected, select] = useState<string | null>(defaultModel);
  const [editing, setEditing] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [busy, setBusy] = useState("");
  const [err, setErr] = useState("");
  const [revision, setRevision] = useState(0);
  const current = selected === null ? undefined :
    models.find(m => m.alias === selected) ?? models.find(m => m.alias === defaultModel) ?? models[0];
  const readOnly = !!current && !["builtin", "user"].includes(current.source);
  const reset = !!current?.builtin_alias;
  const form = useRef<HTMLFormElement>(null);
  const dirty = useRef(false);
  const panel = useRef<HTMLDivElement>(null);
  useEffect(() => {
    panel.current?.scrollTo(0, 0);
    panel.current?.parentElement?.querySelector(".model-list [aria-current=true]")?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [revision, err]);

  function choose(alias: string | null, edit = false) {
    if (dirty.current && !window.confirm("放弃当前配置的未保存更改？")) return;
    dirty.current = false;
    setConfirmDelete(false);
    setErr("");
    select(alias);
    setEditing(edit || alias === null);
    setRevision(r => r + 1);
    if (edit || alias === null) requestAnimationFrame(() => form.current?.querySelector<HTMLInputElement>("input:not([readonly])")?.focus());
  }

  async function mutate(action: string, work: () => Promise<unknown>, message: string, next?: string) {
    setBusy(action);
    setErr("");
    try {
      await work();
      dirty.current = false;
      await onChanged(message);
      choose(next ?? null);
    } catch (error) {
      setErr(error instanceof Error ? error.message : String(error));
    } finally {
      setBusy("");
    }
  }

  return <div className="model-manager">
    <div className="model-list">
      <button className="btn-edge" disabled={!!busy} onClick={() => choose(null)}>
        <Plus size={16}/>添加模型
      </button>
      {["user", "builtin", "workspace"].map(source => {
        const group = models.filter(m => m.source.startsWith(source));
        return group.length > 0 && <div key={source}>
          <small>{{user:"自定义", builtin:"内置", workspace:"工作区"}[source]}</small>
          {group.map(m => (
            <button key={m.alias} disabled={!!busy} aria-current={current?.alias === m.alias}
              title={m.model} onClick={() => choose(m.alias)}>
              <i className={m.key_configured ? "ready" : ""} title={m.key_configured ? "配置就绪，尚未验证连通性" : "未配置密钥"} />
              <span>{m.alias}</span>
              {m.alias === defaultModel && <Star size={13} fill="currentColor" aria-label="默认模型"/>}
            </button>
          ))}
        </div>;
      })}
    </div>
    <div ref={panel} className="model-panel">
      <div className="spread wrap model-heading">
        <strong>{current?.alias || "添加自定义模型"}</strong>
        {current && <div className="row wrap">
          {current.alias === defaultModel ? <span className="tag">默认模型</span> :
            !current.source.includes("untrusted") && <button className="btn-edge" disabled={!!busy || editing}
              onClick={() => mutate("default", () => api.setDefaultModel(current.alias), "已设为默认模型", current.alias)}>
              <Star size={14}/>设为默认
            </button>}
          {!editing && !readOnly && <button className="btn-edge" disabled={!!busy}
            onClick={() => { setEditing(true); setConfirmDelete(false); }}>
            <Pencil size={14}/>编辑
          </button>}
          {current.source === "user" && !editing && <button className="btn-danger" disabled={!!busy}
            onClick={() => setConfirmDelete(true)}>
            <Trash2 size={14}/>{reset ? "恢复内置" : "删除"}
          </button>}
        </div>}
      </div>
      {confirmDelete && current && <div className="model-confirm">
        <span>{reset ? "恢复内置配置" : "删除模型"}「{current.alias}」及其单独保存的密钥？
          {current.alias === defaultModel && !reset && "默认模型将回到 deepseek。"}</span>
        <div className="row">
          <button disabled={!!busy} onClick={() => setConfirmDelete(false)}>取消</button>
          <button disabled={!!busy} className="btn-danger" onClick={() => {
            const next = reset ? current.alias : current.alias === defaultModel ? "deepseek" : defaultModel;
            void mutate("delete", () => api.removeModel(current.alias), reset ? "已恢复内置配置" : "已删除模型", next);
          }}>{reset ? "确认恢复" : "确认删除"}</button>
        </div>
      </div>}
      {err && <div className="model-error" role="alert">{err}</div>}
      {readOnly && <small>此配置由工作区管理，仅供查看。</small>}
      <ModelForm key={(current?.alias ?? "") + ":" + revision} profile={current}
        editing={editing} readOnly={readOnly} busy={busy} form={form}
        onEdit={() => setEditing(true)} onDirty={() => { dirty.current = true; setConfirmDelete(false); }}
        onCancel={() => { dirty.current = false; choose(current?.alias || defaultModel); }}
        onSave={payload => mutate("save", () => current ? api.editModel(current.alias, payload) : api.addModel(payload),
          current ? "已保存模型配置" : "已添加模型", payload.alias)} />
    </div>
  </div>;
}

interface FormProps {
  profile?: ModelProfilePublic;
  editing: boolean;
  readOnly: boolean;
  busy: string;
  form: React.RefObject<HTMLFormElement>;
  onEdit: () => void;
  onDirty: () => void;
  onCancel: () => void;
  onSave: (payload: AddModelInput) => Promise<void>;
}

function ModelForm({ profile, editing, readOnly, busy, form, onEdit, onDirty, onCancel, onSave }: FormProps) {
  const [draft, setDraft] = useState(() => draftFor(profile));
  const [catalog, setCatalog] = useState<Awaited<ReturnType<typeof api.discoverModels>>>();
  const [query, setQuery] = useState("");
  const [showList, setShowList] = useState(false);
  const [testing, setTesting] = useState<string>();
  const [action, setAction] = useState("");
  const [timing, setTiming] = useState<{ model: string; ms: number }>();
  const [error, setError] = useState("");
  const abort = useRef<AbortController>();
  const catalogBox = useRef<HTMLDivElement>(null);
  const promptBox = useRef<HTMLDivElement>(null);
  const feedback = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (showList) catalogBox.current?.scrollIntoView({ block: "nearest" });
  }, [showList, catalog]);
  useEffect(() => {
    if (testing) promptBox.current?.scrollIntoView({ block: "nearest" });
  }, [testing]);
  useEffect(() => {
    if (timing || error) feedback.current?.scrollIntoView({ block: "nearest" });
  }, [timing, error]);
  useEffect(() => () => abort.current?.abort(), []);
  const sameBase = profile && clean(draft.apiBase) === clean(profile.api_base);
  const keep = sameBase && !draft.clear && !draft.key.trim() && draft.env === (profile?.api_key_env || "");
  const disabled = !!busy || !!action;
  const fieldsLocked = !editing || disabled;
  const ready = !!clean(draft.apiBase);
  const model = draft.model.trim();

  function change(patch: Partial<Draft>) {
    if (!editing) onEdit();
    onDirty();
    setError("");
    setTesting(undefined);
    if ("apiBase" in patch || "protocol" in patch || "env" in patch || "key" in patch || "clear" in patch) {
      setCatalog(undefined);
      setTiming(undefined);
      setShowList(false);
    }
    if (patch.model !== undefined && patch.model !== draft.model) {
      if (timing?.model !== patch.model) setTiming(undefined);
      // Prices belong to a specific model, never carry them to a different one.
      Object.assign(patch, { pricing: "unknown", input: "", output: "", cached: "" });
    }
    setDraft(prev => ({ ...prev, ...patch }));
  }

  async function probe(target?: string) {
    if (!ready || disabled) return;
    setError("");
    setTesting(undefined);
    const controller = new AbortController();
    abort.current = controller;
    setAction(target ? "test" : "fetch");
    const connection: ProviderCheck = {
      api_base: clean(draft.apiBase), protocol: draft.protocol,
      api_key: draft.key.trim() || undefined,
      saved_alias: keep ? profile?.alias : undefined,
    };
    try {
      if (draft.env.trim() && !keep && !draft.key.trim()) {
        throw new Error("新设置的环境变量需保存后才能使用。也可以直接填写密钥进行测试。");
      }
      if (target) {
        setTiming(undefined);
        const result = await api.testModel({ ...connection, model: target }, controller.signal);
        setTiming({ model: target, ms: result.latency_ms });
      } else {
        setCatalog(undefined);
        const result = await api.discoverModels(connection, controller.signal);
        setCatalog(result);
        setQuery("");
        setShowList(true);
      }
    } catch (e) {
      if (!controller.signal.aborted) setError(e instanceof Error ? e.message : "请求失败");
    } finally {
      setAction("");
    }
  }

  function save() {
    const payload: AddModelInput = {
      alias: draft.alias.trim(), model, api_base: clean(draft.apiBase), protocol: draft.protocol,
      api_key: draft.key.trim() || undefined, api_key_env: draft.env.trim(),
      free: draft.pricing === "free", max_concurrency: Number(draft.concurrency),
      default_effort: profile?.default_effort ?? "medium", description: profile?.description ?? "",
      set_as_default: draft.makeDefault,
    };
    if (profile) payload.clear_key = draft.clear;
    if (draft.pricing === "complete") {
      payload.input_price_per_1m = Number(draft.input);
      payload.output_price_per_1m = Number(draft.output);
      if (draft.cached) payload.cached_price_per_1m = Number(draft.cached);
    }
    void onSave(payload);
  }

  const matches = catalog?.models.filter(id => id.toLowerCase().includes(query.trim().toLowerCase())) ?? [];
  return <form ref={form} className="model-form" onSubmit={e => {
    e.preventDefault();
    if (editing && !disabled && !testing) save();
  }}>
    {editing && !profile?.builtin_alias && <label>配置别名
      <input className="field-input" required value={draft.alias} disabled={disabled} placeholder="例如 my-glm"
        onChange={e => change({ alias: e.target.value })} />
    </label>}
    <label>Base URL
      <input className="field-input" required type="url" value={draft.apiBase} readOnly={fieldsLocked}
        placeholder="https://example.com/v1" onChange={e => {
          const apiBase = e.target.value;
          change({ apiBase, key: "", env: "", clear: !!profile?.has_saved_key });
        }}/>
    </label>
    <label>API 格式
      <select className="field-select" disabled={fieldsLocked} value={draft.protocol}
        onChange={e => change({ protocol: e.target.value })}>
        <option value="openai-chat">OpenAI Chat Completions</option>
        <option value="openai-responses">OpenAI Responses</option>
        <option value="anthropic">Anthropic Messages</option>
      </select>
    </label>
    <label>API Key
      <input className="field-input" autoComplete="new-password" type="password"
        placeholder={draft.clear ? "原密钥将清除" : profile?.has_saved_key ? "已保存 · 留空保留原密钥" :
          draft.env ? "使用环境变量 " + draft.env : "未填写 · 无密钥的本地服务可留空"}
        value={draft.key} disabled={disabled || readOnly}
        onChange={e => change({ key: e.target.value, clear: false, env: e.target.value ? "" : sameBase ? profile?.api_key_env || "" : "" })}/>
    </label>
    {editing && profile?.has_saved_key && !draft.key && <label className="model-check">
      <input type="checkbox" checked={draft.clear} disabled={!sameBase || disabled}
        onChange={e => change({ clear: e.target.checked })} />
      {sameBase ? "清除已保存的密钥" : "地址已修改，原密钥不会沿用"}
    </label>}
    <div className="spread wrap">
      <label htmlFor="model-id-input">模型 ID</label>
      {!readOnly && <button type="button" className="btn-edge" disabled={!ready || disabled}
        onClick={() => void probe()}><RefreshCw size={14}/>{action === "fetch" ? "正在获取…" : "获取模型列表"}</button>}
    </div>
    <div className="row">
      <input id="model-id-input" className="field-input" required readOnly={fieldsLocked}
        value={draft.model} placeholder="手动输入或从列表选择" onChange={e => change({ model: e.target.value })}/>
      {!readOnly && <button type="button" className="btn-edge" disabled={!ready || !model || disabled}
        onClick={() => setTesting(model)}><Gauge size={15}/>{action === "test" ? "测速中…" : "测速"}</button>}
    </div>
    {testing && <div ref={promptBox} className="model-confirm">
      <span>向 {testing} 发送一次短请求，会使用当前配置，可能产生少量费用。</span>
      <div className="row">
        <button type="button" onClick={() => setTesting(undefined)}>取消</button>
        <button type="button" className="btn-primary" onClick={() => void probe(testing)}>开始测速</button>
      </div>
    </div>}
    <div ref={feedback} aria-live="polite" className="probe-feedback">
      {error && <div className="model-error" role="alert"><CircleAlert size={15}/>{error}</div>}
      {timing && <span><Check size={15}/>{timing.model} · 完整回复 {timing.ms} ms</span>}
      {catalog && <button type="button" aria-expanded={showList} onClick={() => setShowList(!showList)}>
        <ChevronDown size={15} />{catalog.models.length} 个模型{catalog.has_more ? "（首批）" : ""} · 列表请求 {catalog.latency_ms} ms
      </button>}
    </div>
    {showList && catalog && <div ref={catalogBox} className="provider-catalog">
      <label className="row"><Search size={15}/>
        <input type="search" aria-label="搜索模型" placeholder="搜索模型" value={query}
          onKeyDown={e => { if (e.key === "Enter") e.preventDefault(); }}
          onChange={e => setQuery(e.target.value)} />
        <button type="button" className="btn-icon" aria-label="收起模型列表" onClick={() => setShowList(false)}><X size={14}/></button>
      </label>
      <div>
        {matches.length === 0 && <small>没有匹配的模型，可以手动填写 ID。</small>}
        {matches.map(id => <div className="row" key={id}>
          <button type="button" disabled={disabled} title={id} onClick={() => {
            setTesting(undefined);
            if (id !== model) change({ model: id });
            setShowList(false);
          }}><span>{id}</span>{model === id && <Check size={14}/>}</button>
          <button type="button" aria-label={"测速 " + id} title="测速" disabled={disabled}
            onClick={() => setTesting(id)}><Gauge size={15}/></button>
        </div>)}
      </div>
    </div>}
    {editing ? <>
      <label>定价
        <select className="field-select" value={draft.pricing} disabled={disabled}
          onChange={e => change({ pricing: e.target.value })}>
          <option value="unknown">价格未知</option>
          <option value="free">免费 / 本地模型</option>
          <option value="complete">按量计费（美元 / 百万 Token）</option>
          {draft.pricing === "partial" && <option value="partial">价格不完整，请选择定价</option>}
        </select>
      </label>
      {draft.pricing === "complete" && <div className="model-prices">
        {(["input", "cached", "output"] as const).map(k => <label key={k}>
          {{input:"输入", cached:"缓存输入", output:"输出"}[k]}
          <input type="number" className="field-input" min={0} step="any" required={k !== "cached"} disabled={disabled}
            placeholder={k === "cached" ? "同输入" : "0"} value={draft[k]} onChange={e => change({ [k]: e.target.value })}/>
        </label>)}
      </div>}
      <details>
        <summary>高级设置</summary>
        <label>密钥环境变量名
          <input className="field-input" value={draft.env} disabled={disabled || !!draft.key}
            placeholder="例如 ZHIPU_API_KEY" onChange={e => change({ env: e.target.value })}/>
        </label>
        <label>最大并发数
          <input className="field-input" type="number" required min={1} disabled={disabled}
            value={draft.concurrency} onChange={e => change({ concurrency: e.target.value })}/>
        </label>
      </details>
      {!profile?.default && <label className="model-check"><input type="checkbox" checked={draft.makeDefault}
        disabled={disabled} onChange={e => change({ makeDefault: e.target.checked })} />设为默认模型</label>}
      <div className="model-actions">
        <button type="button" className="btn-edge" disabled={disabled} onClick={onCancel}>取消</button>
        <button type="submit" className="btn-primary" disabled={disabled || !ready || !model || !draft.alias.trim() ||
          draft.pricing === "partial" || !!testing}>
          {busy === "save" ? "保存中…" : profile ? "保存修改" : "保存模型"}
        </button>
      </div>
    </> : profile && <small>{priceLabel[profile.pricing_status]} · 最大并发 {profile.max_concurrency}
      {profile.source === "builtin" && " · 编辑后可恢复内置配置"}</small>}
  </form>;
}
