import { formatPercent } from "src/sections/projects/Insights/insightsFormat";

// The All projects page's words and numbers, read from the org overview
// (E21): a week's change in units, a measure, a change in points, and an
// outcome mix as one bar.

/** "+12%" against last week, "New" with none last week, "" with nothing. */
export function changeText(now, before) {
  if (!Number.isFinite(now) || !Number.isFinite(before)) return "";
  if (before === 0) return now > 0 ? "New this week" : "";
  const pct = Math.round(((now - before) / before) * 100);
  if (pct === 0) return "Same as last week";
  return `${pct > 0 ? "+" : ""}${pct}% vs last week`;
}

/** A rate between 0 and 1 as "71%"; any other number as it is. */
export function measureText(value) {
  if (!Number.isFinite(value)) return "–";
  if (value >= 0 && value <= 1) return formatPercent(value);
  return Number(value.toFixed(1)).toLocaleString("en-US");
}

/** A change in a rate as "▲ 3 pts" or "▼ 12 pts". */
export function pointsText(delta) {
  if (!Number.isFinite(delta)) return "";
  const points = Math.round(Math.abs(delta) * 100);
  return `${delta > 0 ? "▲" : "▼"} ${points} ${points === 1 ? "pt" : "pts"}`;
}

/** An outcome mix as the topic an outcome bar draws, or null with none. */
export function outcomeTopic(name, outcomes) {
  if (!outcomes) return null;
  const keys = ["resolved", "partial", "escalated", "unresolved", "unclear"];
  const sessions = keys.reduce((sum, key) => sum + (outcomes[key] ?? 0), 0);
  if (!sessions) return null;
  return { id: name, name, sessions, outcomes };
}
