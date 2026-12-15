const KEYED_TEXT_OPERATORS = ["contains", "not_contains", "starts_with"];

export const filterKeyOf = (row, fieldType, operatorKeys = false) => {
  if (row.operator === "is_not" || row.operator === "not_equals")
    return `${row.field}_not`;
  if (
    operatorKeys &&
    fieldType !== "enum" &&
    KEYED_TEXT_OPERATORS.includes(row.operator)
  )
    return `${row.field}__${row.operator}`;
  return row.field;
};

export const operatorOfKey = (key, fieldMap, operatorKeys) => {
  const keyed =
    operatorKeys && KEYED_TEXT_OPERATORS.find((op) => key.endsWith(`__${op}`));
  if (keyed)
    return { field: key.slice(0, -(keyed.length + 2)), operator: keyed };
  const isNeg = key.endsWith("_not");
  const bare = isNeg ? key.slice(0, -4) : key;
  if (fieldMap[bare]?.type === "enum")
    return { field: bare, operator: isNeg ? "is_not" : "is" };
  if (isNeg) return { field: bare, operator: "not_equals" };
  return { field: bare, operator: operatorKeys ? "equals" : "contains" };
};
