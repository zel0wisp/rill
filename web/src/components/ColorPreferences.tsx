import { useSyncExternalStore } from "react";
import { ArrowUp, Check, Plus, RotateCcw, Sparkles } from "lucide-react";
import type { UiPrefs } from "../types";
import { ink, presets, presetColors, resolveColors, type Colors } from "../colors";

const system = window.matchMedia("(prefers-color-scheme: light)");
function subscribe(listener: () => void) {
  system.addEventListener("change", listener);
  return () => system.removeEventListener("change", listener);
}

export function ColorPreferences({ prefs, onChange }: {
  prefs: UiPrefs;
  onChange: (patch: Partial<UiPrefs>) => void;
}) {
  const light = useSyncExternalStore(subscribe, () => system.matches);
  const mode = prefs.theme === "system" ? (light ? "light" : "dark") : prefs.theme;
  const colors = resolveColors(prefs.colors, mode);
  const setColors = (next: Colors) => onChange({ colors: { ...prefs.colors, [mode]: next } });
  const labels = { accent: "强调色", bubble: "消息气泡", composer: "输入区" };
  const keys = Object.keys(labels) as (keyof Colors)[];
  return (
    <div className="color-prefs">
      <div className="spread wrap">
        <div>界面配色 <small>· {mode === "light" ? "浅色" : "深色"}模式，分开保存</small></div>
        <button onClick={() => setColors(presetColors(0, mode))}><RotateCcw size={14}/>恢复默认配色</button>
      </div>
      <div className="row wrap swatches">
        {presets.map(({ name }, i) => {
          const next = presetColors(i, mode);
          const selected = keys.every(k => next[k] === colors[k]);
          return (
            <button key={name} aria-pressed={selected} onClick={() => setColors(next)}>
              <span style={{ background: next.accent, color: ink(next.accent) }}>{selected && <Check size={13}/>}</span>
              {name}
            </button>
          );
        })}
      </div>
      <div className="palette-grid">
        <div>
          {keys.map(k => (
            <label key={k} className="row">
              <span className="grow">{labels[k]}</span>
              <span className="mono">{colors[k].toUpperCase()}</span>
              <input type="color" aria-label={labels[k]} value={colors[k]}
                onChange={e => setColors({ ...colors, [k]: e.target.value })} />
            </label>
          ))}
        </div>
        <div className="palette-preview">
          <div className="bubble">帮我整理这份文档</div>
          <div className="row"><Sparkles size={15} color="var(--accent)"/>已整理好文档。</div>
          <div className="preview-input row"><Plus size={15}/>输入消息<span className="push"><ArrowUp size={15}/></span></div>
        </div>
      </div>
    </div>
  );
}
