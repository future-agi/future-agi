// Test panel inputs saved with an eval version (`test_mapping` on the version
// row). One bucket per tab, so a dataset column name is never seeded into the
// Tracing tab or a trace field path into the Dataset tab:
//
//   {
//     tracing: { mapping: { var: "span.output" }, project_id, row_type },
//     dataset: { mapping: { var: "column name" } },
//   }
//
// "" in the Tracing mapping is a box the user cleared. It is saved so the tab
// does not map that variable by name again. Dataset boxes cannot be cleared.
//
// The backend replaces only the tabs a save sends and keeps the others, so
// a tab with nothing in it is left out rather than sent empty.

export const TEST_MAPPING_TAB = {
  TRACING: "tracing",
  DATASET: "dataset",
};

const isPlainObject = (value) =>
  !!value && typeof value === "object" && !Array.isArray(value);

// Only mapped variables, plus the cleared ones ("") with `keepCleared`.
export const cleanVariableMapping = (mapping, { keepCleared = false } = {}) => {
  if (!isPlainObject(mapping)) return {};
  return Object.fromEntries(
    Object.entries(mapping).filter(
      ([, value]) => typeof value === "string" && (keepCleared || value !== ""),
    ),
  );
};

const hasEntries = (value) => Object.keys(value).length > 0;

const EMPTY_SEED = Object.freeze({
  tracing: Object.freeze({ mapping: {}, projectId: null, rowType: null }),
  dataset: Object.freeze({ mapping: {} }),
});

// The panel seed for a loaded version: what its Tracing and Dataset tabs
// start from. A version saved before mappings existed seeds nothing.
export const resolveTestMappingSeed = (version) => {
  const saved = version?.test_mapping;
  if (!isPlainObject(saved)) return EMPTY_SEED;
  const tracing = isPlainObject(saved.tracing) ? saved.tracing : {};
  const dataset = isPlainObject(saved.dataset) ? saved.dataset : {};
  return {
    tracing: {
      mapping: cleanVariableMapping(tracing.mapping, { keepCleared: true }),
      projectId:
        typeof tracing.project_id === "string" && tracing.project_id
          ? tracing.project_id
          : null,
      rowType:
        typeof tracing.row_type === "string" && tracing.row_type
          ? tracing.row_type
          : null,
    },
    dataset: { mapping: cleanVariableMapping(dataset.mapping) },
  };
};

const tracingBucket = (state) => {
  if (!state) return null;
  const mapping = cleanVariableMapping(state.mapping, { keepCleared: true });
  if (!hasEntries(mapping) && !state.projectId) return null;
  const bucket = {};
  if (hasEntries(mapping)) bucket.mapping = mapping;
  if (state.projectId) bucket.project_id = state.projectId;
  if (state.rowType) bucket.row_type = state.rowType;
  return bucket;
};

const datasetBucket = (state) => {
  if (!state) return null;
  const mapping = cleanVariableMapping(state.mapping);
  return hasEntries(mapping) ? { mapping } : null;
};

// The `test_mapping` field for Save Version, or null when no tab carries
// anything. A tab the user did not open (or left empty) falls back to the
// seed it was given, so saving never drops a mapping that was on screen.
export const buildTestMappingPayload = (liveByTab, seed = EMPTY_SEED) => {
  const tracing =
    tracingBucket(liveByTab?.tracing) || tracingBucket(seed?.tracing);
  const dataset =
    datasetBucket(liveByTab?.dataset) || datasetBucket(seed?.dataset);
  const payload = {};
  if (tracing) payload.tracing = tracing;
  if (dataset) payload.dataset = dataset;
  return hasEntries(payload) ? payload : null;
};

// Keep only entries for variables the editor still declares. With no
// variables known yet, keep everything rather than wipe a valid mapping.
export const reconcileMappingToVariables = (mapping, variables) => {
  const clean = cleanVariableMapping(mapping, { keepCleared: true });
  if (!Array.isArray(variables) || variables.length === 0) return clean;
  const allowed = new Set(variables);
  return Object.fromEntries(
    Object.entries(clean).filter(([variable]) => allowed.has(variable)),
  );
};

// Whether a saved Dataset mapping value names one of the dataset's columns
// (or a JSON path inside one).
export const datasetMappingValueFits = (value, columnNames) => {
  if (typeof value !== "string" || !value) return false;
  return (columnNames || []).some(
    (column) => value === column || value.startsWith(`${column}.`),
  );
};
