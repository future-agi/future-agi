// Which grid filters a saved version can answer. Pure.
//
// The version table (dataset_version_filters.py) reads the rows a version
// saved: their data columns, paths inside them, and five `system:*` keys. It
// answers 400 to everything else, because results, tags, comments,
// assignments and expressions are not part of a saved row.

/** The `system:*` keys the version table answers. */
export const SNAPSHOT_SYSTEM_KEYS = Object.freeze([
  "system:splits",
  "system:status",
  "system:row_ids",
  "system:source_kind",
  "system:source_project",
]);

// scalar_matches' operators; it reads `not_<op>` as the opposite of `<op>`.
const NULL_OPS = new Set(["is_null", "is_not_null"]);
const COMPARE_OPS = new Set([
  "equals",
  "in",
  "between",
  "contains",
  "starts_with",
  "ends_with",
  "greater_than",
  "greater_than_or_equal",
  "less_than",
  "less_than_or_equal",
]);
const operatorAnswered = (op) =>
  typeof op === "string" &&
  (NULL_OPS.has(op) || COMPARE_OPS.has(op.replace(/^not_/, "")));

/** Ids of the columns a version does not save (outputs, evals, labels …). */
export const generatedColumnIds = (columns) =>
  new Set(
    (columns ?? [])
      .filter((column) => {
        const origin = column?.origin_type ?? column?.originType;
        return Boolean(origin) && String(origin).toUpperCase() !== "OTHERS";
      })
      .map((column) => String(column.id)),
  );

/**
 * Whether the version table can answer an API filter. `generated` comes from
 * generatedColumnIds; a column it does not name is kept, so the server still
 * refuses one that only it can know is missing.
 */
export function isSnapshotFilter(filter, generated = new Set()) {
  const key = String(filter?.column_id ?? "");
  if (!operatorAnswered(filter?.filter_config?.filter_op)) return false;
  if (key.startsWith("system:")) return SNAPSHOT_SYSTEM_KEYS.includes(key);
  // `<column id>::<path>` filters inside that column.
  return !generated.has(key.split("::")[0]);
}

/** The filters of a read of saved rows, without those it can't answer. */
export function snapshotFilters(filters, columns) {
  const generated = generatedColumnIds(columns);
  return (filters ?? []).filter((filter) =>
    isSnapshotFilter(filter, generated),
  );
}

/** The same for a request's params, whose `filters` is JSON text. */
export function snapshotParams(params, columns) {
  if (typeof params?.filters !== "string") return params;
  let filters;
  try {
    filters = JSON.parse(params.filters);
  } catch {
    return params;
  }
  if (!Array.isArray(filters)) return params;
  const kept = snapshotFilters(filters, columns);
  return kept.length === filters.length
    ? params
    : { ...params, filters: JSON.stringify(kept) };
}

/**
 * The dataset's columns from the table reads already in the query cache, so a
 * read of saved rows knows the generated ones without another request.
 */
export const cachedDatasetColumns = (queryClient, datasetId) =>
  ["dataset-detail", "dataset-detail-average"].flatMap((root) =>
    (queryClient?.getQueriesData?.({ queryKey: [root, datasetId] }) ?? [])
      .map(([, response]) => response?.data?.result?.column_config)
      .filter(Array.isArray)
      .flat(),
  );
