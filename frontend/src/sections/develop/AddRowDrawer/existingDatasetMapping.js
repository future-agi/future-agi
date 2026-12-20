export function getExistingDatasetConfigValues(
  sourceColumns = [],
  {
    isAddingToExistingDataset = false,
    targetColumns = [],
    existingMapping = null,
    skipValue = "__skip__",
  } = {},
) {
  const mapping = {};
  const validTargetIds = new Set(
    targetColumns.filter((column) => column?.id).map((column) => column.id),
  );
  const targetColumnIdByName = new Map(
    targetColumns
      .filter((column) => column?.name && column?.id)
      .map((column) => [column.name, column.id]),
  );

  if (sourceColumns.length > 0) {
    for (const column of sourceColumns) {
      const prev = existingMapping?.[column.name];
      const hasPreservedTarget =
        typeof prev === "string" &&
        prev.trim().length > 0 &&
        (isAddingToExistingDataset
          ? prev === skipValue || validTargetIds.has(prev)
          : true);
      if (hasPreservedTarget) {
        mapping[column.name] = prev;
      } else {
        mapping[column.name] = isAddingToExistingDataset
          ? targetColumnIdByName.get(column.name) || ""
          : column.name;
      }
    }
  } else {
    mapping.key = "";
  }

  return { mapping: { ...mapping } };
}

export function mergeTargetDatasetColumns(
  fetchedColumns = [],
  createdColumns = [],
) {
  const byId = new Map();
  for (const column of fetchedColumns || []) {
    if (column?.id) {
      byId.set(column.id, column);
    }
  }
  for (const column of createdColumns || []) {
    if (column?.id && !byId.has(column.id)) {
      byId.set(column.id, column);
    }
  }
  return Array.from(byId.values());
}
