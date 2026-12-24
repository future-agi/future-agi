export const PERIODS = [
  { value: "daily", label: "Daily" },
  { value: "weekly", label: "Weekly" },
  { value: "monthly", label: "Monthly" },
  { value: "total", label: "Total (no reset)" },
];

// One column set for every budget row, per-model rows included, so names,
// limits, periods and switches line up down the whole tab.
export const BUDGET_COLUMNS = "minmax(120px, 1fr) 120px 148px 72px 32px";
export const PRICING_COLUMNS = "minmax(120px, 1fr) 120px 120px 32px";

export const gridSx = (columns) => ({
  display: "grid",
  gridTemplateColumns: columns,
  columnGap: 1.5,
  alignItems: "center",
  minWidth: 520,
});
