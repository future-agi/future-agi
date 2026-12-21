// Global ApexCharts text defaults, so every chart's labels follow the compact
// type scale (11px UI text, 10px small) even when the chart sets no size.
// ApexCharts reads window.Apex when a chart is created; options a chart
// passes itself still win.

const LABEL = "11px";
const SMALL = "10px";
const TITLE = "13px";

export const APEX_DEFAULTS = {
  chart: { fontFamily: "inherit" },
  xaxis: {
    labels: { style: { fontSize: LABEL } },
    title: { style: { fontSize: LABEL } },
  },
  yaxis: {
    labels: { style: { fontSize: LABEL } },
    title: { style: { fontSize: LABEL } },
  },
  legend: { fontSize: LABEL },
  dataLabels: { style: { fontSize: SMALL } },
  tooltip: { style: { fontSize: LABEL } },
  title: { style: { fontSize: TITLE } },
  subtitle: { style: { fontSize: LABEL } },
  noData: { style: { fontSize: LABEL } },
};

export function applyApexDefaults(
  target = typeof window !== "undefined" ? window : undefined,
) {
  if (!target) return;
  const current = target.Apex || {};
  target.Apex = { ...APEX_DEFAULTS, ...current };
}

applyApexDefaults();
