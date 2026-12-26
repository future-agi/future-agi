// Which columns a production import fills, before the person changes anything.

// The names the imports route reads as a row's input or output
// (model_hub dataset_imports.map_rows), so both routes fill the same columns.
const INPUT_NAMES = ["input", "question", "prompt", "instruction"];
const OUTPUT_NAMES = ["output", "response"];

// One import adds at most this many sessions as tasks (MAX_SESSIONS there).
export const MAX_TASK_SESSIONS = 100;

const NEW_COLUMNS = {
  input: { col_name: "input", span_field: "input", data_type: "json" },
  output: { col_name: "output", span_field: "output", data_type: "json" },
};

const columnNamed = (columns, names) =>
  names
    .map((name) => columns.find((c) => c.name?.toLowerCase() === name))
    .find(Boolean);

/**
 * The dataset's columns as an import sees them: the plain ones it may fill, and
 * the names of those that hold a prompt's or another step's results. The server
 * refuses a new column with such a name.
 */
export function splitTargetColumns(all = []) {
  const isPlain = (column) => !column.source || column.source === "OTHERS";
  return {
    columns: all.filter(isPlain),
    resultNames: new Set(
      all.filter((column) => !isPlain(column)).map((column) => column.name),
    ),
  };
}

/**
 * `[{col_name, span_field, data_type}]`: the target's own input and output
 * column, else a new one. A task suite keeps the columns it was made with.
 */
export function defaultProductionMapping(
  columns = [],
  { suite = false, resultNames = new Set() } = {},
) {
  return [
    ["input", columnNamed(columns, INPUT_NAMES)],
    ["output", columnNamed(columns, OUTPUT_NAMES)],
  ]
    .map(([field, column]) => {
      if (!column && suite) return null;
      if (!column)
        return resultNames.has(field)
          ? { ...NEW_COLUMNS[field], col_name: `production_${field}` }
          : NEW_COLUMNS[field];
      return {
        col_name: column.name,
        span_field: field,
        data_type: column.data_type ?? NEW_COLUMNS[field].data_type,
      };
    })
    .filter(Boolean);
}
