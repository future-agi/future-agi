import { SOURCE_LABEL } from "./designReview.constants";

export const sourceLabel = (source) => SOURCE_LABEL[source] || null;

export function commonSource(sources) {
  const counts = new Map();
  sources
    .filter(Boolean)
    .forEach((one) => counts.set(one, (counts.get(one) || 0) + 1));
  return [...counts.entries()].sort((a, b) => b[1] - a[1])[0]?.[0] || null;
}

export function tableUsage(tables, tools) {
  const names = new Set(tables.map((table) => table.name));
  const byTable = new Map(
    tables.map((table) => [table.name, { changes: [], reads: [] }]),
  );
  const none = [];
  tools.forEach((tool) => {
    const changed = (tool.tables_changed || []).filter((name) =>
      names.has(name),
    );
    const read = (tool.tables_read || []).filter(
      (name) => names.has(name) && !changed.includes(name),
    );
    changed.forEach((name) => byTable.get(name).changes.push(tool));
    read.forEach((name) => byTable.get(name).reads.push(tool));
    if (!changed.length && !read.length) none.push(tool);
  });
  return { byTable, none };
}

export const plannedScenarios = (useCases) =>
  useCases.reduce((total, one) => total + (one.planned_scenarios || 0), 0);

export function isParked(createdAt, now, continuedAt, parkAfter) {
  const since = Math.max(
    createdAt ? Date.parse(createdAt) || 0 : 0,
    continuedAt || 0,
  );
  return since > 0 && now - since >= parkAfter;
}

export const kept = (items) => (items || []).filter((item) => !item.removed);

const COLLECTIONS = {
  table: ["tables", "name"],
  tool: ["tools", "name"],
  rule: ["rules", "text"],
  use_case: ["use_cases", "text"],
};

export function removedItems(review) {
  return (review.edits || [])
    .filter((edit) => edit.op === "remove" && COLLECTIONS[edit.kind])
    .map((edit) => {
      const [collection, labelKey] = COLLECTIONS[edit.kind];
      const item = (review[collection] || []).find((one) => one.id === edit.id);
      return (
        item && { editId: edit.edit_id, kind: edit.kind, label: item[labelKey] }
      );
    })
    .filter(Boolean);
}

const FAILED_CODES = new Set([
  "source_processor_unavailable",
  "source_prepare_dispatch_failed",
  "source_no_extractable_text",
  "source_unsupported_type",
  "source_too_large",
  "source_parse_failed",
  "source_content_flagged",
  "source_parser_dependency_missing",
]);

const SOURCE_STATUS = {
  reading: "reading",
  accepting: "adding",
  accepted: "added",
};

function readFrom(item, source) {
  const origin = source.origin || {};
  const [kind, first, second] = item.key.split(":");
  if (kind === "document")
    return (
      origin.document_id === first ||
      source.pin?.source_id === `src_${first.replaceAll("-", "")}`
    );
  if (kind !== "kb" || origin.kind !== "knowledge_base") return false;
  return origin.kb_id === first && (!second || origin.file_id === second);
}

export function sourceRows(items = [], review) {
  const state = review?.state;
  const sources = review?.preview?.sources || [];
  const failures = (review?.preview?.diagnostics || []).filter(
    (one) => one.severity === "blocking" && FAILED_CODES.has(one.code),
  );
  const general = failures.find((one) => !one.span?.source_id);
  return items.map((item) => {
    const found = sources.filter((source) => readFrom(item, source));
    const own = failures.find((one) =>
      found.some((source) => source.pin?.source_id === one.span?.source_id),
    );
    const failure =
      state === "needs_repair" ? own || (!found.length && general) : null;
    const status = !review
      ? "reading"
      : SOURCE_STATUS[state] || (failure ? "failed" : "read");
    return { ...item, status, code: failure?.code || null, found };
  });
}

export function sourcesStep(items, review) {
  if (!items?.length) return null;
  const rows = sourceRows(items, review);
  const failed = rows.find((row) => row.status === "failed");
  if (failed)
    return { state: "stopped", count: rows.length, code: failed.code };
  if (!review || review.state === "reading")
    return { state: "now", count: rows.length };
  return { state: "done", count: rows.length };
}

export const nothingPrepared = (review) =>
  review?.state === "needs_repair" && !review?.draft_digest;

const sourcesFailed = (review) =>
  review?.state === "needs_repair" &&
  (review.preview?.diagnostics || []).some(
    (one) => one.severity === "blocking" && FAILED_CODES.has(one.code),
  );

export function approveBlockedBy({ designReading, sourceReview, acceptable }) {
  if (designReading) return "readingAgent";
  if (!sourceReview || sourceReview.state === "reading")
    return "readingSources";
  if (sourceReview.state === "accepting") return "addingSources";
  if (sourcesFailed(sourceReview)) return "sourceFailed";
  if (!acceptable?.ready || !acceptable?.body) return "sourceChoices";
  return null;
}
