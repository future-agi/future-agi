import { fmtCount } from "src/sections/common/format/fmt";
import { httpSourcesOf } from "../httpRetryModel";

// Re run of one whole output column in the original results view (pure).
// Reads the rows' column_config and the experiment detail as the server
// answers them, in snake_case.

const isOutput = (column) =>
  column?.origin_type === "experiment" && Boolean(column.source_id);

/**
 * The source ids whose output columns can be run again whole, for a person
 * who may run experiments: the prompts and agents of the experiment. Left
 * out, because the server would refuse them: HTTP sources, which it sends
 * again only behind their own confirm (ClassicHttpRetry), sources that run
 * outside Future AGI, and experiments from before snapshots.
 */
export function rerunSourceIdsOf(columns, detail, mayRun) {
  if (!mayRun || !detail?.snapshot_dataset_id) return [];
  const runHere =
    (detail.prompt_configs?.length ?? 0) + (detail.agent_configs?.length ?? 0);
  if (!runHere) return [];
  const others = new Set([
    ...httpSourcesOf(detail).map((source) => source.id),
    ...(detail.harness_configs ?? []).map((source) => String(source.id)),
  ]);
  const ids = (columns ?? [])
    .filter(isOutput)
    .map((column) => String(column.source_id))
    .filter((id) => !others.has(id));
  return [...new Set(ids)];
}

/** The names of every output column one source fills (an agent can fill more). */
export const rerunColumnNames = (columns, sourceId) =>
  (columns ?? [])
    .filter(
      (column) => isOutput(column) && String(column.source_id) === sourceId,
    )
    .map((column) => column.name);

export const rerunColumnTitle = (names) =>
  names.length === 1
    ? `Re-run “${names[0]}”?`
    : `Re-run ${names.length} columns of one agent?`;

/** What the confirm says; `rows` is null when they could not be counted. */
export function rerunColumnLines({ names, rows, failedOnly }) {
  const cells =
    rows == null
      ? "all cells"
      : rows * names.length === 1
        ? "its 1 cell"
        : `all ${fmtCount(rows * names.length, "cell")}`;
  const quoted = names.map((name) => `“${name}”`).join(", ");
  return [
    failedOnly
      ? `Only the cells of ${quoted} in rows that errored or failed a check run again, out of ${cells}, and are scored again. Their new results replace the ones shown. The other results stay.`
      : `This runs ${cells} of ${quoted} again and scores them again. The new results replace the ones shown.`,
    "No other output column runs again. Every call to a model costs money.",
  ];
}
