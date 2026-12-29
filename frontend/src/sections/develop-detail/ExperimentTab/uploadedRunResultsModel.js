// What UploadedRunResults shows of the dataset's results read. Pure.

const SCORED_TYPES = new Set(["eval", "check"]);

/** A stored value as text: the SDK and the CLI upload `{text: "…"}`. */
export function valueText(value) {
  if (value == null) return "";
  if (typeof value === "string") return value;
  if (typeof value === "object" && !Array.isArray(value)) {
    const keys = Object.keys(value);
    if (keys.length === 1 && typeof value[keys[0]] === "string")
      return value[keys[0]];
  }
  return JSON.stringify(value);
}

export const errorText = (error) =>
  typeof error === "string" ? error : valueText(error?.message ?? error);

/**
 * The dataset columns the rows hold an input for, in the dataset's order. A
 * column deleted since the run keeps its values but has no name to show.
 */
export function inputColumnsOf(rows, columns) {
  const held = new Set(
    (rows ?? []).flatMap((row) => Object.keys(row?.inputs?.values ?? {})),
  );
  return (columns ?? [])
    .filter((column) => held.has(column?.id))
    .map(({ id, name }) => ({ id, name }));
}

/**
 * The row's number on the dataset's Data tab. The results read counts its own
 * rows (`row_label`), in another order.
 */
export const rowNumberOf = (row) =>
  Number.isInteger(row?.metadata?.order)
    ? row.metadata.order + 1
    : row?.row_label ?? null;

export const scoredMetricsOf = (summary) =>
  (summary?.metrics ?? []).filter((metric) => SCORED_TYPES.has(metric?.type));

const numberText = (value) =>
  Number.isInteger(value) ? String(value) : value.toFixed(2);

/** One score: its verdict when it has one, else its value. */
export function scoreCell(score) {
  const reason = score?.explanation ?? "";
  if (typeof score?.passed === "boolean") {
    const { value, passed } = score;
    const graded = typeof value === "number" && value !== 0 && value !== 1;
    return {
      label: `${passed ? "Pass" : "Fail"}${graded ? ` · ${numberText(value)}` : ""}`,
      role: passed ? "success" : "danger",
      reason,
    };
  }
  if (score?.value == null) return { label: "Not scored", role: null, reason };
  return {
    label:
      typeof score.value === "number"
        ? numberText(score.value)
        : valueText(score.value),
    role: null,
    reason,
  };
}
