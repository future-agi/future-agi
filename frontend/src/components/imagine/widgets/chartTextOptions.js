import { escapeHtml } from "src/sections/dashboards/widgetUtils";

// Format text values rendered inside ApexCharts legend and tooltip HTML nodes
// so span names and saved-view labels always display as plain text.
export const chartText = (v) =>
  escapeHtml(Array.isArray(v) ? v.join(" ") : String(v ?? ""));

export const escapedLegendFormatter = (name) => chartText(name);

// Line and area charts pass the 1-based position of the point, not its
// category; ApexCharts keeps the category names in globals.categoryLabels.
const tooltipHeading = (value, { dataPointIndex, w } = {}) =>
  chartText(w?.globals?.categoryLabels?.[dataPointIndex] ?? value);

export const escapedTooltip = {
  x: { formatter: tooltipHeading },
  y: {
    formatter: chartText,
    title: { formatter: (name) => (name ? `${chartText(name)}: ` : "") },
  },
};

const toNumber = (v) => {
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
};

// Pie and donut charts use numeric series values directly in tooltips.
export const numericSeries = (series) =>
  (Array.isArray(series) ? series : []).map((v) => toNumber(v) ?? 0);

// Axis charts only draw x and y values; drop extra per-point fields such as z
// and goals so they are not rendered in tooltip markup.
const toXYPoint = (p) => {
  if (Array.isArray(p)) return [p[0], p[1]];
  if (p && typeof p === "object") return { x: p.x, y: p.y };
  return p;
};

export const xySeries = (series) =>
  (Array.isArray(series) ? series : []).map((s) =>
    s && typeof s === "object"
      ? {
          ...s,
          data: Array.isArray(s.data) ? s.data.map(toXYPoint) : [],
        }
      : { data: [] },
  );
