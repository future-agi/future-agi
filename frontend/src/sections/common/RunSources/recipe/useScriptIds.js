// The ids a generated script needs (dataset, reserved experiment and run
// ids, run label, input column, tries, keys), from a slot's `dataset` and
// `ids` props plus lane Ra's reserved ids (same query the drawer uses).
import { useReservedIds } from "src/sections/develop-detail/Experiment/reservedIds";

const letterOf = (label) => String(label ?? "").replace(/^#\d+/, "") || "A";
const EXPECTED_COL =
  /^(expected|output|answer|label|target|ground_truth|reference|gold)/i;
const INPUT_HINT_COL =
  /(prompt|input|question|query|task|instruction|message|text)/i;
const isExcludedCol = (c) =>
  EXPECTED_COL.test(String(c?.role ?? "").trim()) ||
  EXPECTED_COL.test(String(c?.name ?? "").trim());

const fallbackInputColumn = (columns) => {
  const list = (columns ?? []).filter((c) => c?.name);
  return (
    list.find((c) => String(c?.role ?? "").toLowerCase() === "input")?.name ??
    list.find((c) => INPUT_HINT_COL.test(c.name) && !isExcludedCol(c))?.name ??
    list.find((c) => !isExcludedCol(c))?.name ??
    list[0]?.name ??
    null
  );
};

export default function useScriptIds(
  dataset,
  ids = {},
  { enabled = true, fallbackInput = "input" } = {},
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
      fallbackInputColumn(dataset?.sample?.columns) ??
      fallbackInput,
    tries: ids.tries ?? ids.run?.trials ?? dataset?.trials,
    rowIds: ids.rowIds?.length ? ids.rowIds : undefined,
    keys: dataset?.keys,
    token: ids.token,
  };
}
