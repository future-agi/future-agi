import { sanitizeCsvFormula, toCsv } from "src/sections/common/export/writers";

export function formatWidgetTsvCell(cell) {
  if (typeof cell !== "string") return sanitizeCsvFormula(cell);
  const flat = cell.replace(/[\t\r\n]+/g, " ");
  return /^\s*"/.test(flat) ? `'${flat}` : sanitizeCsvFormula(flat);
}

export function buildWidgetTable({
  previewSeries,
  aggColumnLabel,
  isDistributionChart,
  formatBucket,
  getSeriesScalar,
}) {
  const header = [
    "Metric",
    aggColumnLabel,
    // Distribution columns are score ranges, not dates.
    ...(previewSeries[0]?.data || []).map((pt) =>
      isDistributionChart ? pt.x : formatBucket(pt.x),
    ),
  ];
  const rows = previewSeries.map((s) => {
    // Agg column header is aggregation-derived, so the value must
    // honour that aggregation too.
    const avg = getSeriesScalar(s.data, s.aggregation, s.aggregateValue);
    return [
      s.name,
      avg == null || !Number.isFinite(avg) ? "—" : Number(avg.toFixed(2)),
      ...s.data.map((pt) => (pt.y != null ? pt.y : "")),
    ];
  });
  return { header, rows };
}

export function buildWidgetExportCsv(header, rows) {
  return toCsv(
    rows,
    header.map((label, i) => ({ key: i, label })),
  );
}

export function buildWidgetCopyTsv(header, rows) {
  return [header, ...rows]
    .map((r) => r.map(formatWidgetTsvCell).join("\t"))
    .join("\n");
}
