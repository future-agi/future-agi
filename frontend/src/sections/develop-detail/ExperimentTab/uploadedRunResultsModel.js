// What UploadedRunResults shows of the dataset's results read. Pure.

const UUID = /^[\da-f]{8}(-[\da-f]{4}){3}-[\da-f]{12}$/i;
const isRecord = (value) =>
  value != null && typeof value === "object" && !Array.isArray(value);

/** A stored value as text: the SDK and the CLI upload `{text: "…"}`. */
export function valueText(value) {
  if (value == null) return "";
  if (typeof value === "string") return value;
  if (isRecord(value)) {
    const keys = Object.keys(value);
    if (keys.length === 1 && typeof value[keys[0]] === "string")
      return value[keys[0]];
  }
  return JSON.stringify(value);
}

export const errorText = (error) =>
  typeof error === "string" ? error : valueText(error?.message ?? error);

/**
 * A row's inputs, one value per column. The results read keys them by column
 * name (`{question: "…"}`; the second of two equal names is `name (id)`). A
 * row stored with an expected value keeps the stored form, keyed by column id
 * (`{values: {id: "…"}}`).
 */
const inputsOf = (row) => {
  const inputs = row?.inputs;
  if (inputs == null) return {};
  if (!isRecord(inputs)) return { input: inputs };
  return isRecord(inputs.values) && Object.keys(inputs).length === 1
    ? inputs.values
    : inputs;
};

/**
 * The columns the rows hold an input for: the dataset's, in its order, then
 * names the dataset no longer has. `keys` = what a row may hold the column's
 * value under. A column deleted since the run that left only its id has no
 * name to show.
 */
export function inputColumnsOf(rows, columns) {
  const held = new Set(
    (rows ?? []).flatMap((row) => Object.keys(inputsOf(row))),
  );
  const named = new Set();
  const known = (columns ?? []).map(({ id, name }) => {
    const keys = [id, `${name} (${id})`];
    if (!named.has(name)) keys.push(name);
    named.add(name);
    return { id, name, keys };
  });
  const claimed = new Set(known.flatMap((column) => column.keys));
  return [
    ...known.filter((column) => column.keys.some((key) => held.has(key))),
    ...[...held]
      .filter((key) => !claimed.has(key) && !UUID.test(key))
      .map((key) => ({ id: key, name: key, keys: [key] })),
  ];
}

/** The row's value for one of `inputColumnsOf`'s columns. */
export function inputValue(row, column) {
  const inputs = inputsOf(row);
  return inputs[column.keys.find((key) => Object.hasOwn(inputs, key))];
}

/**
 * The row's number on the dataset's Data tab. The results read counts its own
 * rows (`row_label`), in another order.
 */
export const rowNumberOf = (row) =>
  Number.isInteger(row?.metadata?.order)
    ? row.metadata.order + 1
    : row?.row_label ?? null;

/**
 * The run's evaluations. A metric's `type` is its output type (pass_fail,
 * percentage, deterministic, or null when the evaluator declares none), so
 * only a system number (cost, latency) is left out.
 */
export const scoredMetricsOf = (summary) =>
  (summary?.metrics ?? []).filter(
    (metric) =>
      metric?.key && metric.kind !== "system" && metric.type !== "system",
  );

const numberText = (value) =>
  Number.isInteger(value) ? String(value) : value.toFixed(2);

/**
 * One score: its verdict when it has one, else its value. `trials` holds the
 * verdict of each try; tries that disagree show how many passed.
 */
export function scoreCell(score) {
  const reason = score?.explanation ?? "";
  const verdicts = (score?.trials ?? []).filter((v) => typeof v === "boolean");
  const passes = verdicts.filter(Boolean).length;
  if (passes > 0 && passes < verdicts.length)
    return {
      label: `${passes} of ${verdicts.length} passed`,
      role: "warning",
      reason,
    };
  const passed = verdicts.length ? passes > 0 : score?.passed;
  if (typeof passed === "boolean") {
    const { value } = score;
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
