import {
  chartText,
  escapedLegendFormatter,
  escapedTooltip,
} from "src/components/charts/chartTextOptions";

export { chartText, escapedLegendFormatter, escapedTooltip };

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
