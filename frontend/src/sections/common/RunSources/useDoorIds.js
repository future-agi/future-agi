// What the wizard's context fills into the Your code panels (SdkDoorPanel,
// YourCodeRunnerPanel): one reading of it for the CLI commands, the SDK
// snippet, the notebook and the full script. The ids are keyed on their
// values, so a parent render does not build the scripts again.
import { useMemo } from "react";
import { pickFallbackInputColumn } from "./runOnRows";

const inputColumnOf = (context, columns) =>
  context.dataset?.inputColumn ??
  context.inputColumn ??
  pickFallbackInputColumn(columns);

/**
 * @param {object|undefined} context  `{dataset: {id, name, inputColumn?,
 *   sample?: {rows, columns}}, experimentId, runId?, runLabel, runName?,
 *   tries, rowIds?, evals, collectorUrl?}`
 * @param {string} publishedCollector  the install's own trace collector
 * @returns {{ids: object, sample: {rows: object[], columns: object[]}}}
 */
export default function useDoorIds(context, publishedCollector) {
  const c = context ?? {};
  const sample = {
    rows: c.dataset?.sample?.rows ?? [],
    columns: c.dataset?.sample?.columns ?? [],
  };
  const key = JSON.stringify({
    datasetId: c.dataset?.id ?? "",
    datasetName: c.dataset?.name ?? "",
    experimentId: c.experimentId ?? "",
    runId: c.runId ?? undefined,
    runLabel: c.runLabel || c.runName || "",
    inputColumn: inputColumnOf(c, sample.columns),
    tries: c.tries,
    rowIds: c.rowIds?.length ? c.rowIds : undefined,
    evals: c.evals ?? [],
    // The wizard's when it holds one, else the one this install publishes.
    collectorUrl: c.collectorUrl || publishedCollector,
  });
  const ids = useMemo(() => JSON.parse(key), [key]);
  return { ids, sample };
}
