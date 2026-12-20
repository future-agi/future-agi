export function getExistingDatasetConfigValues(
  sourceColumns = [],
  { isAddingToExistingDataset = false, targetColumns = [] } = {},
) {
  const mapping = {};
  const targetColumnIdByName = new Map(
    targetColumns
      .filter((column) => column?.name && column?.id)
      .map((column) => [column.name, column.id]),
  );

  if (sourceColumns.length > 0) {
    for (const column of sourceColumns) {
      mapping[column.name] = isAddingToExistingDataset
        ? targetColumnIdByName.get(column.name) || ""
        : column.name;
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
