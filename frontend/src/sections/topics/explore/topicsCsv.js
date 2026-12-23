// One lens's topics as a CSV file. Its first line names the sample, so the
// file never reads as all sessions.

const HEADER = [
  "Topic",
  "Sessions",
  "Share %",
  "Resolution rate %",
  "Resolved",
  "Partly",
  "Escalated",
  "Unresolved",
];
const OUTCOMES = ["resolved", "partial", "escalated", "unresolved"];

// A text cell a spreadsheet would read as a formula is kept as text, even
// with spaces before the sign.
const FORMULA = /^(\s*[=+\-@]|[\t\r])/;

// Text is always quoted, so a separator inside it (a comma, or the semicolon
// some regional settings split on) never starts a new cell. Numbers are bare.
export function csvCell(value) {
  if (value == null) return "";
  if (typeof value === "number") return String(value);
  let text = String(value);
  if (FORMULA.test(text)) text = `'${text}`;
  return `"${text.replace(/"/g, '""')}"`;
}

const csvLine = (cells) => cells.map(csvCell).join(",");

// 0.4166… as 41.7; blank when there is no value.
const percent = (value) =>
  value == null ? null : Math.round(value * 1000) / 10;

/** "From report <id>: sample of N sessions, as of <date>" */
export const csvSampleLine = (sample) =>
  `From report ${sample.report_id}: sample of ${sample.n} sessions, as of ${sample.as_of}`;

/**
 * The sample line, a header, then one row per topic in the given order.
 * A topic with no outcomes leaves its rate and outcome cells blank.
 */
export function topicsCsv(overview, topics = overview.topics) {
  const measure = overview.measure;
  const rate = !measure || measure.unit === "pct";
  const header = [...HEADER];
  if (measure?.label) {
    const suffix = { pct: " %", usd: " USD", ms: " ms" }[measure.unit] ?? "";
    header[3] = measure.label + suffix;
  }
  const rows = topics.map((t) => [
    t.name,
    t.sessions,
    percent(t.share),
    rate ? percent(t.measure?.value) : t.measure?.value,
    ...OUTCOMES.map((id) => (t.outcomes ? t.outcomes[id] ?? 0 : null)),
  ]);
  const note = overview.subset ? ` · ${overview.subset.matched} matched` : "";
  return [[csvSampleLine(overview.sample) + note], header, ...rows]
    .map(csvLine)
    .join("\n");
}

const slug = (text) =>
  String(text ?? "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");

/**
 * topics-<project>-<grouping>.csv ("topics-support-agent-what-users-want"):
 * the grouping by its name when given, else its id for a name that is
 * missing or has no letters to keep; the project id stands in for a
 * missing name.
 */
export const topicsCsvName = (project, projectId, lensId, lensName) =>
  `topics-${slug(project) || slug(projectId) || "project"}-${slug(lensName) || slug(lensId) || "topics"}.csv`;

/**
 * Saves the text as a file in the browser's downloads. The byte order mark
 * tells Excel the file is UTF-8, so "–" and non-English names read right.
 */
export function saveCsv(text, fileName) {
  const url = URL.createObjectURL(
    new Blob(["﻿", text], { type: "text/csv;charset=utf-8" }),
  );
  const link = document.createElement("a");
  link.href = url;
  link.download = fileName;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
