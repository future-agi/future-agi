import { orderRowsByView } from "./leaderboardModel";
import {
  columnValueFormatter,
  metricTitle,
  splitRunName,
} from "./metricDisplay";

/** Escape one CSV cell per RFC-4180 and neutralize spreadsheet formula prefixes. */
export function escapeCsvCell(raw) {
  if (raw == null) return "";
  let text = String(raw);
  if (/^[=+\-@\t\r]/.test(text)) {
    text = `'${text}`;
  }
  if (/[",\n\r]/.test(text)) {
    return `"${text.replace(/"/g, '""')}"`;
  }
  return text;
}

/**
 * Build a CSV string for a standalone leaderboard's visible eligible ranked
 * rows, including the selected ranking metric, rank, run/model identity, and
 * all board columns.
 */
export function buildLeaderboardCsv(board, { view = null } = {}) {
  const columns = board?.columns ?? [];
  const rows = board?.rows ?? [];
  const unranked = board?.unranked ?? [];
  const rankingColKey =
    view?.column ?? board?.definition?.sort?.column ?? columns[0]?.key ?? "";
  const rankingCol = columns.find((c) => c.key === rankingColKey) ?? null;
  const orderedRows = orderRowsByView(rows, view);

  const formatters = Object.fromEntries(
    columns.map((c) => [
      c.key,
      columnValueFormatter(
        c,
        [...rows, ...unranked].map((r) => r.values?.[c.key]),
      ),
    ]),
  );

  const headers = [
    "Rank",
    "Run ID",
    "Run",
    "Model",
    "Prompt",
    "Dataset",
    "Experiment",
    "Selected Metric",
    "Selected Metric Value",
    ...columns.map((c) => metricTitle(c)),
    "Created At",
  ];

  const lines = [headers.map(escapeCsvCell).join(",")];
  for (const row of orderedRows) {
    const { model, prompt } = splitRunName(row.name);
    const selectedRaw = rankingCol ? row.values?.[rankingCol.key] : null;
    const selectedFormatted =
      rankingCol && Number.isFinite(selectedRaw)
        ? formatters[rankingCol.key](selectedRaw)
        : "";
    const metricCells = columns.map((c) => {
      const val = row.values?.[c.key];
      return Number.isFinite(val) ? formatters[c.key](val) : "";
    });
    const record = [
      row.rank ?? "",
      row.run_id ?? "",
      row.name ?? row.label ?? "",
      model || row.name || "",
      prompt || "",
      row.dataset ?? "",
      row.experiment_name ?? "",
      rankingCol ? metricTitle(rankingCol) : "",
      selectedFormatted,
      ...metricCells,
      row.created_at ?? "",
    ];
    lines.push(record.map(escapeCsvCell).join(","));
  }
  return lines.join("\n");
}

export function leaderboardCsvFilename(board) {
  const raw = String(board?.definition?.name || "leaderboard")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return `${raw || "leaderboard"}-ranked-results.csv`;
}

/** Trigger a browser download of the ranked leaderboard CSV. */
export function downloadLeaderboardCsv(board, { view = null } = {}) {
  const csv = buildLeaderboardCsv(board, { view });
  const filename = leaderboardCsvFilename(board);
  const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.style.display = "none";
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  setTimeout(() => URL.revokeObjectURL(url), 0);
  return { filename, rowCount: (board?.rows ?? []).length, csv };
}
