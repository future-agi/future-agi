// Shared helpers for the Usage page: product groups, period options, money
// formatting, cycle dates, projections and the series behind the chart and
// the breakdown table.

import { formatExactMoney } from "src/sections/common/format/money";

export const PLAN_SHORT_LABEL = Object.freeze({
  developer: "Developer",
  free: "Developer",
  team: "Team",
  payg: "Team",
  business: "Business",
  enterprise: "Enterprise",
});

// The period dropdown in the page header. Values are the month counts the
// usage API takes ("current" is the open billing cycle).
export const PERIOD_OPTIONS = Object.freeze([
  { value: "current", label: "This cycle" },
  { value: "3", label: "Last 3 months" },
  { value: "6", label: "Last 6 months" },
  { value: "12", label: "Last 12 months" },
]);

// Every metered dimension belongs to exactly one product group. A key the
// map does not know lands in "Other" so the rows still add up to the total.
// `optional` groups only show once they have usage or cost.
export const PRODUCT_GROUPS = Object.freeze([
  {
    key: "models",
    label: "Models & AI Gateway",
    colorIndex: 0,
    dimensions: [
      "ai_credits",
      "gateway_requests",
      "gateway_cache_hits",
      "gateway_logs_gb",
      "mcp_tool_calls",
      "mcp_byo_calls",
      "mcp_managed_calls",
      "trigger_events",
      "protect_ai_checks",
      "model_passthrough_usd",
      "paid_tool_upstream_usd",
    ],
  },
  {
    key: "sandboxes",
    label: "Sandboxes & Deployments",
    colorIndex: 1,
    dimensions: [
      "sandbox_compute",
      "sandbox_minutes",
      "sandbox_vcpu_hours",
      "sandbox_ram_gib_hours",
      "deployment_vcpu_hours",
      "deployment_ram_gib_hours",
      "deployment_edge_requests",
    ],
  },
  {
    key: "observe",
    label: "Observe & Evaluations",
    colorIndex: 2,
    dimensions: [
      "tracing_events",
      "observe_ingestion",
      "observe_ingest_gb",
      "retention_extended_gb_month",
      "error_feed_traces",
      "eval_runs",
      "eval_code_checks",
      "eval_judge_runs",
      "simulation",
      "rl_environment_model_usd",
      "simulate_text_tokens",
      "text_sim_tokens",
      "voice_sim_minutes",
      "real_call_scoring_minutes",
    ],
  },
  {
    key: "storage",
    label: "Storage & Memory",
    colorIndex: 3,
    optional: true,
    dimensions: [
      "storage",
      "living_memory",
      "memory_storage_gb_month",
      "memory_extraction_tokens",
      "memory_vault_tokens",
      "memory_dreaming_tokens",
    ],
  },
  {
    key: "other",
    label: "Other",
    colorIndex: 4,
    optional: true,
    dimensions: [],
  },
]);

const GROUP_BY_DIMENSION = new Map(
  PRODUCT_GROUPS.flatMap((group) =>
    group.dimensions.map((key) => [key, group.key]),
  ),
);

/** The product group key a usage dimension rolls up into. */
export function groupKeyForDimension(dimensionKey) {
  const direct = GROUP_BY_DIMENSION.get(dimensionKey);
  if (direct) return direct;
  const key = String(dimensionKey || "");
  if (key.startsWith("sandbox_") || key.startsWith("deployment_")) {
    return "sandboxes";
  }
  if (key.startsWith("memory_")) {
    return "storage";
  }
  if (key.startsWith("observe_") || key.startsWith("eval_")) {
    return "observe";
  }
  if (key.startsWith("mcp_") || key.startsWith("gateway_")) {
    return "models";
  }
  return "other";
}

const cost = (dim) => {
  const value = Number(dim?.estimated_cost || 0);
  return Number.isFinite(value) ? value : 0;
};

const hasActivity = (dim) =>
  cost(dim) > 0 || Number(dim?.current_usage || 0) > 0;

/**
 * Product group rows for the breakdown table: each group's dimensions, cost
 * and share of `total`. Groups with no dimensions are left out, and optional
 * groups (Storage & Memory, Other) only appear once they have usage or cost.
 */
export function buildProductGroups(dimensions = [], total) {
  const byGroup = new Map(PRODUCT_GROUPS.map((g) => [g.key, []]));
  (dimensions || []).forEach((dim) => {
    byGroup.get(groupKeyForDimension(dim.key)).push(dim);
  });
  const rowsTotal =
    total ?? (dimensions || []).reduce((sum, dim) => sum + cost(dim), 0);
  return PRODUCT_GROUPS.map((group) => {
    const dims = byGroup.get(group.key);
    const groupCost = dims.reduce((sum, dim) => sum + cost(dim), 0);
    return {
      key: group.key,
      label: group.label,
      colorIndex: group.colorIndex,
      dimensions: dims,
      cost: groupCost,
      share: rowsTotal > 0 ? (groupCost / rowsTotal) * 100 : 0,
      visible: dims.length > 0 && (!group.optional || dims.some(hasActivity)),
    };
  }).filter((group) => group.visible);
}

/**
 * Daily spend stacked by product group. Each dimension's daily usage is
 * priced so its period sum equals its estimated cost, then summed into its
 * group. Returns the sorted dates and one series per group that spent.
 */
export function buildGroupSpendSeries(dimensions = [], seriesByKey = {}) {
  const totals = new Map();
  const dates = new Set();
  (dimensions || []).forEach((dim) => {
    const points = seriesByKey[dim.key];
    if (!Array.isArray(points) || points.length === 0) return;
    const usageSum = points.reduce((s, p) => s + Number(p.usage || 0), 0);
    const perUnit = usageSum > 0 ? cost(dim) / usageSum : 0;
    if (perUnit <= 0) return;
    const groupKey = groupKeyForDimension(dim.key);
    const byDate = totals.get(groupKey) || new Map();
    points.forEach((p) => {
      const date = String(p.date).slice(0, 10);
      dates.add(date);
      byDate.set(
        date,
        (byDate.get(date) || 0) + Number(p.usage || 0) * perUnit,
      );
    });
    totals.set(groupKey, byDate);
  });
  const sortedDates = [...dates].sort();
  const series = PRODUCT_GROUPS.filter((g) => totals.has(g.key)).map((g) => {
    const byDate = totals.get(g.key);
    return {
      key: g.key,
      label: g.label,
      colorIndex: g.colorIndex,
      data: sortedDates.map((date) => byDate.get(date) || 0),
    };
  });
  return { dates: sortedDates, series };
}

export function fMoney(value) {
  const num = Number(value || 0);
  const rounded = Number.isFinite(num) ? Math.round(num * 100) / 100 : 0;
  return formatExactMoney(rounded, {
    grouping: true,
    minimumFractionDigits: 2,
    missing: "—",
  });
}

export function fPct(value, digits = 1) {
  if (!Number.isFinite(value)) return "0%";
  return `${value.toFixed(digits)}%`;
}

const MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

function parseDay(value) {
  if (!value) return null;
  const [y, m, d] = String(value).slice(0, 10).split("-").map(Number);
  if (!y || !m || !d) return null;
  return new Date(Date.UTC(y, m - 1, d));
}

/**
 * "Dec 1–31" (same month), "Nov 15 – Dec 14" (same year), or
 * "Dec 15, 2026 – Jan 14, 2027" when the range crosses a year.
 */
export function formatCycleRange(start, end) {
  const s = parseDay(start);
  const e = parseDay(end);
  if (!s || !e) return "";
  const sameYear = s.getUTCFullYear() === e.getUTCFullYear();
  if (sameYear && s.getUTCMonth() === e.getUTCMonth()) {
    return `${MONTHS[s.getUTCMonth()]} ${s.getUTCDate()}–${e.getUTCDate()}`;
  }
  if (sameYear) {
    return `${MONTHS[s.getUTCMonth()]} ${s.getUTCDate()} – ${MONTHS[e.getUTCMonth()]} ${e.getUTCDate()}`;
  }
  return `${MONTHS[s.getUTCMonth()]} ${s.getUTCDate()}, ${s.getUTCFullYear()} – ${MONTHS[e.getUTCMonth()]} ${e.getUTCDate()}, ${e.getUTCFullYear()}`;
}

/** Elapsed share of a billing cycle, 0–100, plus day counts. */
export function cycleProgress(start, end, now = new Date()) {
  const s = parseDay(start);
  const e = parseDay(end);
  if (!s || !e) return null;
  const dayMs = 86400000;
  const totalDays = Math.max(1, Math.round((e - s) / dayMs) + 1);
  const today = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
  const elapsed = Math.min(
    totalDays,
    Math.max(0, Math.floor((today - s) / dayMs) + 1),
  );
  return {
    totalDays,
    elapsedDays: elapsed,
    pct: (elapsed / totalDays) * 100,
  };
}

/**
 * Projected end-of-period spend from each dimension's projected usage:
 * billable usage scales from (current − free) to (projected − free).
 */
export function projectedSpend(dimensions = [], periodMonthCount = 1) {
  return dimensions.reduce((sum, dim) => {
    const cost = Number(dim.estimated_cost || 0);
    const free = Number(dim.free_allowance || 0) * periodMonthCount;
    const current = Number(dim.current_usage || 0);
    const projected = Math.max(current, Number(dim.projected_usage || 0));
    const billedNow = current - free;
    if (cost <= 0 || billedNow <= 0) {
      return sum + cost;
    }
    return sum + cost * (Math.max(0, projected - free) / billedNow);
  }, 0);
}

/**
 * Daily spend series from per-dimension usage series: each dimension's
 * usage is priced so its period sum equals its estimated cost.
 */
export function buildSpendSeries(dimensions = [], seriesByKey = {}) {
  const byDate = new Map();
  dimensions.forEach((dim) => {
    const series = seriesByKey[dim.key];
    if (!Array.isArray(series) || series.length === 0) return;
    const usageSum = series.reduce((s, p) => s + Number(p.usage || 0), 0);
    const cost = Number(dim.estimated_cost || 0);
    const perUnit = usageSum > 0 ? cost / usageSum : 0;
    series.forEach((p) => {
      const key = String(p.date).slice(0, 10);
      byDate.set(key, (byDate.get(key) || 0) + Number(p.usage || 0) * perUnit);
    });
  });
  const dates = [...byDate.keys()].sort();
  let running = 0;
  return dates.map((date) => {
    const daily = byDate.get(date);
    running += daily;
    return { date, daily, cumulative: running };
  });
}

/**
 * Spend per workspace across dimensions: each dimension's estimated cost is
 * split by that dimension's per-workspace usage share.
 */
export function buildWorkspaceAttribution(
  dimensions = [],
  workspacesByKey = {},
) {
  const totals = new Map();
  dimensions.forEach((dim) => {
    const rows = workspacesByKey[dim.key];
    if (!Array.isArray(rows) || rows.length === 0) return;
    const usageSum = rows.reduce((s, r) => s + Number(r.usage || 0), 0);
    if (usageSum <= 0) return;
    const cost = Number(dim.estimated_cost || 0);
    rows.forEach((r) => {
      const id = r.workspace_id || r.workspace_name;
      const prev = totals.get(id) || { id, name: r.workspace_name, spend: 0 };
      prev.spend += (Number(r.usage || 0) / usageSum) * cost;
      totals.set(id, prev);
    });
  });
  const list = [...totals.values()].sort((a, b) => b.spend - a.spend);
  const sum = list.reduce((s, r) => s + r.spend, 0);
  return list.map((r) => ({
    ...r,
    share: sum > 0 ? (r.spend / sum) * 100 : 0,
  }));
}

export function downloadCsv(filename, headers, rows) {
  const csv = [headers, ...rows]
    .map((r) =>
      r.map((v) => `"${String(v ?? "").replace(/"/g, '""')}"`).join(","),
    )
    .join("\n");
  const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
