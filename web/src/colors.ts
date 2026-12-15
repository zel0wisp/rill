export type Colors = { accent: string; bubble: string; composer: string };
export type Scheme = "light" | "dark";
export type ColorSettings = Partial<Record<Scheme, Colors>>;

export const presets = [
  { name: "海蓝", dark: ["#93bcff", "#193e76", "#18191f"], light: ["#245db3", "#d9eaff", "#f7f9fd"] },
  { name: "鸢紫", dark: ["#b9a3ff", "#46376c", "#201e29"], light: ["#704dc8", "#eae2ff", "#faf8ff"] },
  { name: "松绿", dark: ["#79d8bc", "#154e46", "#142322"], light: ["#116c59", "#cef2e6", "#f4fbf8"] },
  { name: "陶土", dark: ["#f4ae86", "#693928", "#251e1b"], light: ["#a04c24", "#ffe5d6", "#fff9f4"] },
  { name: "蔷薇", dark: ["#efa4bf", "#602d47", "#261b23"], light: ["#ac3565", "#fce0eb", "#fff7fa"] },
  { name: "石墨", dark: ["#c8cbd3", "#363941", "#1c1d20"], light: ["#464e5b", "#e6e8ee", "#f6f7f9"] },
];

export function presetColors(index: number, scheme: Scheme): Colors {
  const [accent, bubble, composer] = presets[index][scheme];
  return { accent, bubble, composer };
}

export function resolveColors(settings: ColorSettings | undefined, scheme: Scheme) {
  const saved = settings?.[scheme];
  const defaults = presetColors(0, scheme);
  for (const key of Object.keys(defaults) as (keyof Colors)[]) {
    if (saved && /^#[0-9a-f]{6}$/i.test(saved[key])) defaults[key] = saved[key];
  }
  return defaults;
}

function channels(hex: string) {
  return [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16));
}

function luminance(hex: string) {
  const [r, g, b] = channels(hex).map(n => {
    const s = n / 255;
    return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

export function ink(hex: string) {
  return luminance(hex) > 0.179 ? "#000000" : "#ffffff";
}

// The chosen color stays exact on filled buttons. Text accents must also work against the page.
function readableAccent(hex: string, scheme: Scheme) {
  const light = scheme === "light";
  const rgb = channels(hex);
  for (let i = 0; i <= 20; i++) {
    const mixed = "#" + rgb.map(n => Math.round(n + ((light ? 0 : 255) - n) * i / 20).toString(16).padStart(2, "0")).join("");
    if (light ? luminance(mixed) <= 0.13 : luminance(mixed) >= 0.33) return mixed;
  }
  return light ? "#000000" : "#ffffff";
}

export function applyColors(colors: Colors, scheme: Scheme) {
  const accent = readableAccent(colors.accent, scheme);
  const foreground = ink(colors.accent);
  const vars = {
    "--accent": accent,
    "--primary": colors.accent,
    "--primary-ink": foreground,
    "--primary-hover": "color-mix(in srgb, var(--primary) 90%, " + (foreground === "#ffffff" ? "black" : "white") + ")",
    "--tint": "color-mix(in srgb, var(--accent) 11%, var(--card))",
    "--bubble": colors.bubble,
    "--bubble-ink": ink(colors.bubble),
    "--composer": colors.composer,
    "--composer-ink": ink(colors.composer),
  };
  for (const [key, value] of Object.entries(vars)) document.body.style.setProperty(key, value);
}
