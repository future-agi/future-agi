// Entry cover tiles (manifest `cover: {emoji, from, to}`) and publisher
// monograms. Self-drawn from DS theme tokens, so a Hub page loads no
// third-party image and adapts cleanly to light and dark mode.

const COLOR_TOKENS = {
  slate: { dataIndex: 7, cssVar: "var(--ds-data-8)" },
  gray: { dataIndex: 7, cssVar: "var(--ds-data-8)" },
  zinc: { dataIndex: 7, cssVar: "var(--ds-data-8)" },
  stone: { dataIndex: 7, cssVar: "var(--ds-data-8)" },
  red: { status: "danger", cssVar: "var(--ds-status-danger-fg)" },
  orange: { dataIndex: 5, cssVar: "var(--ds-data-6)" },
  amber: { dataIndex: 3, cssVar: "var(--ds-data-4)" },
  yellow: { dataIndex: 3, cssVar: "var(--ds-data-4)" },
  lime: { dataIndex: 6, cssVar: "var(--ds-data-7)" },
  green: { status: "success", cssVar: "var(--ds-status-success-fg)" },
  emerald: { dataIndex: 2, cssVar: "var(--ds-data-3)" },
  teal: { dataIndex: 2, cssVar: "var(--ds-data-3)" },
  cyan: { dataIndex: 2, cssVar: "var(--ds-data-3)" },
  sky: { dataIndex: 1, cssVar: "var(--ds-data-2)" },
  blue: { dataIndex: 1, cssVar: "var(--ds-data-2)" },
  indigo: { dataIndex: 0, cssVar: "var(--ds-data-1)" },
  violet: { dataIndex: 0, cssVar: "var(--ds-data-1)" },
  purple: { dataIndex: 0, cssVar: "var(--ds-data-1)" },
  fuchsia: { dataIndex: 4, cssVar: "var(--ds-data-5)" },
  pink: { dataIndex: 4, cssVar: "var(--ds-data-5)" },
  rose: { status: "danger", cssVar: "var(--ds-status-danger-fg)" },
};

const FALLBACK = [
  { dataIndex: 0, cssVar: "var(--ds-data-1)" },
  { dataIndex: 1, cssVar: "var(--ds-data-2)" },
];

const MONO = [
  { dataIndex: 0, cssVar: "var(--ds-data-1)" },
  { dataIndex: 1, cssVar: "var(--ds-data-2)" },
  { dataIndex: 2, cssVar: "var(--ds-data-3)" },
  { dataIndex: 3, cssVar: "var(--ds-data-4)" },
  { dataIndex: 4, cssVar: "var(--ds-data-5)" },
  { dataIndex: 5, cssVar: "var(--ds-data-6)" },
  { dataIndex: 6, cssVar: "var(--ds-data-7)" },
];

function resolveToken(token, theme) {
  if (!theme?.palette) return token.cssVar;
  if (token.status) {
    const role = theme.palette.status?.[token.status];
    if (role?.fg) return role.fg;
    if (token.status === "danger")
      return theme.palette.error?.main || token.cssVar;
    if (token.status === "success")
      return theme.palette.success?.main || token.cssVar;
  }
  const dataColor = theme.palette.data?.[token.dataIndex];
  if (dataColor) return dataColor;
  return theme.palette.primary?.main || token.cssVar;
}

export function coverColors(cover, theme) {
  const from = resolveToken(COLOR_TOKENS[cover?.from] || FALLBACK[0], theme);
  const to = resolveToken(COLOR_TOKENS[cover?.to] || FALLBACK[1], theme);
  return [from, to];
}

export function coverEmoji(cover) {
  const emoji = typeof cover?.emoji === "string" ? cover.emoji : "";
  return emoji.slice(0, 4) || "◆";
}

export function monogram(name, handle, theme) {
  const source = String(name || handle || "?").trim();
  const letter = source.charAt(0).toUpperCase() || "?";
  let hash = 0;
  for (const ch of String(handle || source)) hash = (hash * 31 + ch.charCodeAt(0)) >>> 0;
  return { letter, color: resolveToken(MONO[hash % MONO.length], theme) };
}
