export function sanitizeSyntheticColumn(item, description, property, extraFields = {}) {
  return {
    name: item.name,
    data_type: item.data_type,
    description,
    property,
    ...extraFields,
  };
}
