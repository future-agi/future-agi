// The ids a generated script needs (dataset, reserved experiment and run
// ids, run label, input column, tries, keys), from a slot's `dataset` and
// `ids` props plus lane Ra's reserved ids (same query the drawer uses).
import { useReservedIds } from "src/sections/develop-detail/Experiment/reservedIds";

const letterOf = (label) => String(label ?? "").replace(/^#\d+/, "") || "A";

export default function useScriptIds(
  dataset,
  ids = {},
  { enabled = true } = {},
) {
  const datasetId = ids.datasetId ?? dataset?.id;
  const { data: reserved } = useReservedIds(datasetId, { enabled });
  return {
    datasetId,
    datasetName: dataset?.name,
    experimentId: reserved?.experimentId ?? null,
    runId: ids.runId ?? reserved?.runIds?.[letterOf(ids.runLabel)] ?? null,
    runLabel: ids.runLabel,
    inputColumn:
      dataset?.inputColumn ??
      dataset?.sample?.columns?.find(
        (c) => String(c?.role ?? "").toLowerCase() === "input",
      )?.name ??
      "input",
    tries: ids.tries ?? ids.run?.trials ?? dataset?.trials,
    rowIds: ids.rowIds?.length ? ids.rowIds : undefined,
    keys: dataset?.keys,
    token: ids.token,
  };
}
