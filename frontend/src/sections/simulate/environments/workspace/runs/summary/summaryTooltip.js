import { escapeHtml } from "src/sections/dashboards/widgetUtils";

export const scoreLabel = (v) => (v == null ? "-" : `${v}%`);

const tooltipText = (v) => escapeHtml(String(v ?? ""));

// ApexCharts writes the tooltip title, series names and values as HTML, so all
// three are escaped here to read as plain text. The series and categories themselves stay
// as they are: the axis labels are SVG text and need no escaping.
// A line chart passes the title formatter the run's position, not its label, so
// the label is looked up by index.
export const summaryTooltip = (categories) => ({
  shared: true,
  intersect: false,
  x: {
    formatter: (value, { dataPointIndex } = {}) =>
      tooltipText(categories[dataPointIndex] ?? value),
  },
  y: {
    formatter: (v) => tooltipText(scoreLabel(v)),
    title: { formatter: (name) => (name ? `${tooltipText(name)}: ` : "") },
  },
});
