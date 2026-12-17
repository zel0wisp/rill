import type { DeliveryCheck } from "../types";

const sections = {
  notes: "用户补充", constraints: "必须遵守的约束", decisions: "已确认的决策",
  progress: "已有成果", remaining: "尚待解决的问题", output: "预期交付物",
};
type Handoff = Record<keyof typeof sections, string>;
const fields = Object.keys(sections) as (keyof Handoff)[];

export function handoffText(value: Handoff) {
  return fields.filter(key => value[key].trim())
    .map(key => "\n\n【" + sections[key] + "】\n" + value[key].trim()).join("");
}

export function HandoffEditor({value, change, count, reference}: {
  value: Handoff; change: (v: Handoff) => void; count: number; reference?: string;
}) {
  return <section className="automation-fields">
    <strong>任务交接</strong>
    <div className="form-grid">
      {fields.map(key => <label className="field-label" key={key}
        style={key === "notes" || key === "output" ? {gridColumn:"1 / -1"} : undefined}>
        {sections[key]}{key === "notes" && " · 已带入 " + count + " 条"}
        <textarea className="field-textarea" rows={key === "notes" ? 4 : 2}
          placeholder="按需填写" value={value[key]} onChange={e => change({...value, [key]: e.target.value})}/>
      </label>)}
    </div>
    {reference && <details>
      <summary>查看最近一次模型回复 · 仅供参考，不会自动发送</summary>
      <p className="handoff-reference">{reference}</p>
    </details>}
    <label className="row"><input type="checkbox" required/>我已核对目标和交接内容，同意按以上要求执行</label>
  </section>;
}

export type FileRule = {
  kind: Exclude<DeliveryCheck["kind"], "human_review">;
  path: string; size: string; keys: string; arrays: string; count: string;
};

const splitKeys = (raw: string) => [...new Set(raw.split(/[,，]/).map(s => s.trim()).filter(Boolean))];

export function deliveryChecks(rules: FileRule[], review: boolean): DeliveryCheck[] {
  const checks: DeliveryCheck[] = rules.map(rule => {
    const base = {kind: rule.kind, path: rule.path.trim(), min_bytes: Number(rule.size)};
    if (rule.kind === "junit_passed") return {...base, required_keys: splitKeys(rule.keys)};
    if (rule.kind !== "json_schema") return base;
    const required_keys = splitKeys(rule.keys);
    const nonempty_list_keys = splitKeys(rule.arrays);
    const min_items = Number(rule.count);
    if (!required_keys.length && !nonempty_list_keys.length && !min_items)
      throw new Error("请填写必填字段、数组字段或根数组最低条数。");
    if (required_keys.length && min_items && !nonempty_list_keys.length)
      throw new Error("请指定要统计条数的数组字段。");
    return {...base, required_keys, nonempty_list_keys, min_items};
  });
  if (review || !checks.length) checks.push({kind: "human_review"});
  return checks;
}

export function DeliveryEditor({rules, change, review, setReview}: {
  rules: FileRule[]; change: (r: FileRule[]) => void; review: boolean; setReview: (b: boolean) => void;
}) {
  const update = (index: number, patch: Partial<FileRule>) =>
    change(rules.map((rule, i) => i === index ? {...rule, ...patch} : rule));
  return <section className="automation-fields">
    <div className="spread">
      <strong>验收条件 · 全部满足后交付</strong>
      <button type="button" className="btn-edge" onClick={() =>
        change([...rules, {kind: "file_nonempty", path: "", size: "1", keys: "", arrays: "", count: ""}])}>
        + 添加文件检查
      </button>
    </div>
    {rules.map((rule, i) => <div className="delivery-rule" key={i}>
      <div className="spread">
        <strong>检查 {i + 1}</strong>
        <button type="button" className="btn-edge" onClick={() => change(rules.filter((_, j) => i !== j))}>移除</button>
      </div>
      <div className="form-grid">
        <label className="field-label">检查方式
          <select className="field-select" value={rule.kind}
            onChange={e => update(i, {kind: e.target.value as FileRule["kind"], keys: "", arrays: "", count: ""})}>
            <option value="file_nonempty">文件非空或达到指定大小</option>
            <option value="json_valid">有效 JSON</option>
            <option value="json_schema">JSON 字段与条数</option>
            <option value="junit_passed">JUnit 测试报告全部通过</option>
          </select>
        </label>
        <label className="field-label">交付路径（相对工作区）
          <input className="field-input" required value={rule.path} placeholder="docs/report.json"
            onChange={e => update(i, {path: e.target.value})}/>
        </label>
        <label className="field-label">最小文件大小（字节）
          <input className="field-input" type="number" required min={1} value={rule.size}
            onChange={e => update(i, {size: e.target.value})}/>
        </label>
        {rule.kind === "junit_passed" && <label className="field-label">指定测试名称（可选，逗号分隔）
          <input className="field-input" value={rule.keys} placeholder="test_save, test_load"
            onChange={e => update(i, {keys: e.target.value})}/>
          <small>仅核对 JUnit XML 报告，不运行测试。失败、错误或跳过都会阻止交付。</small>
        </label>}
        {rule.kind === "json_schema" && <>
          <label className="field-label">顶层必填字段（逗号分隔）
            <input className="field-input" value={rule.keys} placeholder="title, source"
              onChange={e => update(i, {keys: e.target.value})}/>
          </label>
          <label className="field-label">顶层数组字段（每个数组都须非空）
            <input className="field-input" value={rule.arrays} placeholder="rows, records"
              onChange={e => update(i, {arrays: e.target.value})}/>
          </label>
          <label className="field-label">每个数组最低条数（只填此项检查根数组）
            <input className="field-input" type="number" min={1} value={rule.count} placeholder="100"
              onChange={e => update(i, {count: e.target.value})}/>
          </label>
        </>}
      </div>
    </div>)}
    <label className="row">
      <input type="checkbox" checked={review || !rules.length} disabled={!rules.length}
        onChange={e => setReview(e.target.checked)}/>
      {rules.length ? "检查全部通过后，仍需我签收" : "我来验收"}
    </label>
    <small>{rules.length && !review ? "全部检查通过即可自动完成。请自行核对内容质量。" :
      "你可以在任务中心查看交付物并确认完成。"}</small>
  </section>;
}
