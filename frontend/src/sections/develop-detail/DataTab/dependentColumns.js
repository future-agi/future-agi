import escapeRegExp from "lodash/escapeRegExp";

const ORIGIN_TO_OPERATION_TYPE = {
  api_call: "api_call",
  classification: "classify",
  conditional: "conditional",
  extracted_entities: "extract_entities",
  extracted_json: "extract_json",
  python_code: "execute_code",
  vector_db: "vector_db",
};

const RUNNING_COLUMN_STATUSES = new Set([
  "Editing",
  "ExperimentEvaluation",
  "NotStarted",
  "PartialRun",
  "Queued",
  "Running",
]);

const FAILED_COLUMN_STATUSES = new Set(["Cancelled", "Error", "Failed"]);

// The backend activities that run these columns allow time_limit=3600
// (model_hub/views/dynamic_columns.py), so wait up to an hour per column.
const COLUMN_RUN_TIMEOUT_MS = 60 * 60 * 1000;

const getColumnId = (column) =>
  String(column?.field ?? column?.id ?? column?.col?.id ?? "");

const getColumnName = (column) =>
  column?.headerName ?? column?.name ?? column?.col?.name ?? "";

const getColumnOriginType = (column) =>
  column?.originType ??
  column?.origin_type ??
  column?.col?.originType ??
  column?.col?.origin_type;

const getColumnMetadata = (column) =>
  column?.metadata ?? column?.col?.metadata ?? {};

const getColumnStatus = (column) => column?.status ?? column?.col?.status ?? "";

const addExactReference = (value, knownColumnIds, references) => {
  if (typeof value !== "string") return;

  const reference = value.trim();
  const columnId = knownColumnIds.find(
    (candidateId) =>
      reference === candidateId ||
      reference.startsWith(`${candidateId}.`) ||
      reference.startsWith(`${candidateId}[`),
  );
  if (columnId) {
    references.add(columnId);
  }
};

const addTemplateReferences = (value, knownColumnIds, references) => {
  if (typeof value !== "string") return;

  Array.from(value.matchAll(/\{\{\s*([^}]+?)\s*\}\}/g)).forEach((match) =>
    addExactReference(match[1], knownColumnIds, references),
  );
};

const addTemplateReferencesDeep = (value, knownColumnIds, references) => {
  if (typeof value === "string") {
    addTemplateReferences(value, knownColumnIds, references);
    return;
  }

  if (Array.isArray(value)) {
    value.forEach((item) =>
      addTemplateReferencesDeep(item, knownColumnIds, references),
    );
    return;
  }

  if (value && typeof value === "object") {
    Object.values(value).forEach((item) =>
      addTemplateReferencesDeep(item, knownColumnIds, references),
    );
  }
};

const addApiBodyReferences = (body, knownColumnIds, references) => {
  if (typeof body === "string") {
    addTemplateReferences(body, knownColumnIds, references);
    return;
  }

  if (body && typeof body === "object" && !Array.isArray(body)) {
    Object.values(body).forEach((value) =>
      addTemplateReferences(value, knownColumnIds, references),
    );
  }
};

const addApiCallReferences = (metadata, knownColumnIds, references) => {
  const config = metadata?.config ?? metadata ?? {};

  addTemplateReferences(config.url, knownColumnIds, references);
  addApiBodyReferences(config.body, knownColumnIds, references);

  Object.values(config.params ?? {}).forEach((parameter) => {
    if (parameter?.type === "Variable") {
      addExactReference(parameter.value, knownColumnIds, references);
      addTemplateReferences(parameter.value, knownColumnIds, references);
    }
  });

  Object.values(config.headers ?? {}).forEach((header) => {
    if (header?.type === "Variable") {
      addExactReference(header.value, knownColumnIds, references);
      addTemplateReferences(header.value, knownColumnIds, references);
    }
  });
};

const addPythonCodeReferences = (code, columnsByName, references) => {
  if (typeof code !== "string") return;

  const referencedNames = new Set();
  const accessPatterns = [
    /kwargs\s*\.\s*get\s*\(\s*(["'])(.*?)\1/g,
    /kwargs\s*\[\s*(["'])(.*?)\1\s*\]/g,
  ];

  accessPatterns.forEach((pattern) => {
    Array.from(code.matchAll(pattern)).forEach((match) =>
      referencedNames.add(match[2]),
    );
  });

  referencedNames.forEach((name) => {
    (columnsByName.get(name) ?? []).forEach((columnId) =>
      references.add(columnId),
    );
  });
};

const addConditionalReferences = (
  metadata,
  knownColumnIds,
  columnsByName,
  references,
) => {
  (metadata?.config ?? []).forEach((branch) => {
    addTemplateReferences(branch?.condition, knownColumnIds, references);

    const node = branch?.branch_node_config ?? {};
    const config = node?.config ?? {};

    switch (node?.type) {
      case "classification":
      case "extract_entities":
      case "extract_json":
      case "column_value":
        addExactReference(config.column_id, knownColumnIds, references);
        break;
      case "retrieval":
      case "vector_db":
        addExactReference(config.column_id, knownColumnIds, references);
        addExactReference(config.query_key, knownColumnIds, references);
        break;
      case "extract_code":
      case "execute_code":
        addPythonCodeReferences(config.code, columnsByName, references);
        break;
      case "api_call":
        addApiCallReferences(config, knownColumnIds, references);
        break;
      case "run_prompt":
        addTemplateReferencesDeep(config, knownColumnIds, references);
        break;
      case "conditional":
        addConditionalReferences(
          config,
          knownColumnIds,
          columnsByName,
          references,
        );
        break;
      default:
        break;
    }
  });
};

export const getColumnDependencyIds = (column, allColumns) => {
  const knownColumnIds = allColumns.map(getColumnId).filter(Boolean);
  const columnsByName = new Map();

  allColumns.forEach((candidate) => {
    const name = getColumnName(candidate);
    const id = getColumnId(candidate);
    if (!name || !id) return;
    columnsByName.set(name, [...(columnsByName.get(name) ?? []), id]);
  });

  const references = new Set();
  const metadata = getColumnMetadata(column);

  switch (getColumnOriginType(column)) {
    case "classification":
    case "extracted_entities":
    case "extracted_json":
      addExactReference(metadata.column_id, knownColumnIds, references);
      break;
    case "vector_db":
      addExactReference(metadata.column_id, knownColumnIds, references);
      addExactReference(metadata.query_key, knownColumnIds, references);
      break;
    case "api_call":
      addApiCallReferences(metadata, knownColumnIds, references);
      break;
    case "python_code":
      addPythonCodeReferences(metadata.code, columnsByName, references);
      break;
    case "conditional":
      addConditionalReferences(
        metadata,
        knownColumnIds,
        columnsByName,
        references,
      );
      break;
    default:
      break;
  }

  return [...references];
};

/** Every text inside a stored setting, however it is nested. */
const textsIn = (value) => {
  if (typeof value === "string") return [value];
  if (!value || typeof value !== "object") return [];
  return Object.values(value).flatMap(textsIn);
};

const TEMPLATE_TAG = /\{\{[\s\S]*?\}\}|\{%[\s\S]*?%\}/g;
const F_STRING_TAG = /\{[^{}]*\}/g;

/**
 * The columns that the tags of these texts use, by id or by name. A tag can be
 * an expression, `{{ Tone | upper }}` or `{% if Tone %}`, so any whole word
 * counts: a column too many only waits, a missed one is read while it is empty.
 * `onlySure` leaves out a word inside a longer tag, `{{ Expected Tone }}`.
 */
const columnsInTags = (texts, tagPattern, allColumns, onlySure) => {
  const tags = texts.flatMap((text) => text.match(tagPattern) ?? []);
  if (!tags.length) return [];
  const [before, after] = onlySure
    ? ["^\\{\\{?[{#^\\s]*", "\\s*[}.|\\[]"]
    : ["(^|[^\\p{L}\\p{N}_])", "($|[^\\p{L}\\p{N}_])"];
  const isUsed = (word) => {
    const pattern = new RegExp(`${before}${escapeRegExp(word)}${after}`, "u");
    return tags.some((tag) => pattern.test(tag));
  };
  return allColumns
    .filter((column) =>
      [getColumnId(column), getColumnName(column)].filter(Boolean).some(isUsed),
    )
    .map(getColumnId);
};

/**
 * The columns a prompt reads. `config` is what retrieve_run_prompt_column_config
 * answers: its messages use column names, also where the prompt was saved by id.
 */
export const getPromptDependencyIds = (
  config,
  allColumns,
  { onlySure = false } = {},
) => {
  const settings = config.run_prompt_config ?? {};
  const format =
    settings.template_format ?? settings.configuration?.template_format;
  return columnsInTags(
    textsIn(config.messages),
    format === "f-string" ? F_STRING_TAG : TEMPLATE_TAG,
    allColumns,
    onlySure,
  );
};

// Tags in these eval settings are the eval's own variables, not columns
// (eval_runner.py update_config_list_values).
const EVAL_PROMPT_SETTINGS = new Set([
  "rule_prompt",
  "criteria",
  "instructions",
]);
const EVAL_ORIGIN_TYPES = new Set(["evaluation", "evaluation_reason"]);

/**
 * The columns an eval reads: its mapping, its settings, or the whole row, which
 * `onlySure` leaves out.
 */
export const getEvalDependencyIds = (
  evaluation,
  allColumns,
  { onlySure = false } = {},
) => {
  const config = evaluation?.config ?? {};
  const knownColumnIds = allColumns.map(getColumnId).filter(Boolean);
  const references = new Set();

  const settings = textsIn(
    Object.entries(config.config ?? {})
      .filter(([key]) => !EVAL_PROMPT_SETTINGS.has(key))
      .map(([, value]) => value),
  );
  [...textsIn(evaluation?.mapping ?? config.mapping), ...settings].forEach(
    (text) => addExactReference(text, knownColumnIds, references),
  );
  columnsInTags(settings, TEMPLATE_TAG, allColumns, onlySure).forEach((id) =>
    references.add(id),
  );
  if (onlySure) return [...references];

  const injected = {
    ...config.data_injection,
    ...config.run_config?.data_injection,
  };
  // The spellings of common/utils/data_injection.py.
  if (
    injected.full_row ||
    injected.fullRow ||
    injected.dataset_row ||
    injected.datasetRow
  ) {
    // Not the other evals: two such evals would wait for each other.
    allColumns
      .filter((column) => !EVAL_ORIGIN_TYPES.has(getColumnOriginType(column)))
      .forEach((column) => references.add(getColumnId(column)));
  }

  return [...references];
};

export const findDependentColumns = (sourceColumnId, allColumns) => {
  const normalizedSourceId = String(sourceColumnId);
  const queuedSourceIds = [normalizedSourceId];
  const visitedColumnIds = new Set([normalizedSourceId]);
  const dependentsById = new Map();

  while (queuedSourceIds.length) {
    const currentSourceId = queuedSourceIds.shift();

    allColumns.forEach((column) => {
      const columnId = getColumnId(column);
      if (!columnId || visitedColumnIds.has(columnId)) return;

      const dependencyIds = getColumnDependencyIds(column, allColumns);
      if (!dependencyIds.includes(currentSourceId)) return;

      const operationType =
        ORIGIN_TO_OPERATION_TYPE[getColumnOriginType(column)];
      if (operationType) {
        visitedColumnIds.add(columnId);
        queuedSourceIds.push(columnId);
        dependentsById.set(columnId, {
          id: columnId,
          name: getColumnName(column),
          operationType,
          dependencyIds,
        });
      }
    });
  }

  const sortedDependents = [];
  const remainingDependents = [...dependentsById.values()];
  const completedIds = new Set([normalizedSourceId]);

  while (remainingDependents.length) {
    const nextIndex = remainingDependents.findIndex((column) =>
      column.dependencyIds
        .filter((dependencyId) => dependentsById.has(dependencyId))
        .every((dependencyId) => completedIds.has(dependencyId)),
    );

    const selectedIndex = nextIndex === -1 ? 0 : nextIndex;
    const [nextColumn] = remainingDependents.splice(selectedIndex, 1);
    sortedDependents.push(nextColumn);
    completedIds.add(nextColumn.id);
  }

  return sortedDependents;
};

export const getColumnDescriptor = (column, fallbackId = "") => ({
  id: getColumnId(column) || String(fallbackId),
  name: getColumnName(column),
});

export const toggleDependentColumnSelection = ({
  columnId,
  selectedIds,
  dependentColumns,
}) => {
  const selected = new Set(selectedIds);
  const dependentsById = new Map(
    dependentColumns.map((column) => [column.id, column]),
  );

  if (selected.has(columnId)) {
    selected.delete(columnId);

    let changed = true;
    while (changed) {
      changed = false;
      dependentColumns.forEach((column) => {
        if (
          selected.has(column.id) &&
          column.dependencyIds.some(
            (dependencyId) =>
              dependentsById.has(dependencyId) && !selected.has(dependencyId),
          )
        ) {
          selected.delete(column.id);
          changed = true;
        }
      });
    }
  } else {
    const selecting = new Set();
    const selectWithDependencies = (id) => {
      if (selected.has(id) || selecting.has(id)) return;
      selecting.add(id);
      const column = dependentsById.get(id);
      column?.dependencyIds.forEach((dependencyId) => {
        if (dependentsById.has(dependencyId)) {
          selectWithDependencies(dependencyId);
        }
      });
      selecting.delete(id);
      selected.add(id);
    };

    selectWithDependencies(columnId);
  }

  return dependentColumns
    .map((column) => column.id)
    .filter((id) => selected.has(id));
};

export const waitForColumnCompletion = async ({
  columnId,
  fetchColumns,
  // Same cadence as the grid's own poll of running columns (DevelopDataV2).
  pollInterval = 5000,
  maxAttempts = Math.ceil(COLUMN_RUN_TIMEOUT_MS / pollInterval) + 1,
  wait = (duration) =>
    new Promise((resolve) => {
      setTimeout(resolve, duration);
    }),
}) => {
  const poll = async (attempt) => {
    const columns = await fetchColumns();
    const column = columns.find(
      (candidate) => getColumnId(candidate) === String(columnId),
    );

    if (!column) {
      throw new Error(`Column ${columnId} is no longer available.`);
    }

    const status = getColumnStatus(column);
    if (status === "Completed") return column;

    if (FAILED_COLUMN_STATUSES.has(status)) {
      throw new Error(
        `${getColumnName(column) || "Column"} finished with status ${status}.`,
      );
    }

    if (!RUNNING_COLUMN_STATUSES.has(status)) {
      throw new Error(
        `${getColumnName(column) || "Column"} has unexpected status ${status || "unknown"}.`,
      );
    }

    if (attempt >= maxAttempts - 1) {
      throw new Error(`Timed out waiting for column ${columnId} to finish.`);
    }

    await wait(pollInterval);
    return poll(attempt + 1);
  };

  return poll(0);
};

export const rerunDependentColumnsInOrder = async ({
  sourceColumnId,
  dependentColumns,
  fetchColumns,
  rerunColumn,
  waitOptions,
}) => {
  await waitForColumnCompletion({
    columnId: sourceColumnId,
    fetchColumns,
    ...waitOptions,
  });

  await dependentColumns.reduce(
    (previous, column) =>
      previous.then(async () => {
        await rerunColumn(column);
        await waitForColumnCompletion({
          columnId: column.id,
          fetchColumns,
          ...waitOptions,
        });
      }),
    Promise.resolve(),
  );
};
