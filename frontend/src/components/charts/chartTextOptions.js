import { escapeHtml } from "src/sections/dashboards/widgetUtils";

// Format text values rendered inside ApexCharts legend and tooltip HTML nodes
// so caller-supplied names always display as plain text.
export const chartText = (v) =>
  escapeHtml(Array.isArray(v) ? v.join(" ") : String(v ?? ""));

export const escapedLegendFormatter = (name) => chartText(name);

export const escapedTooltip = {
  x: { formatter: chartText },
  y: {
    formatter: chartText,
    title: { formatter: (name) => (name ? `${chartText(name)}: ` : "") },
  },
};
