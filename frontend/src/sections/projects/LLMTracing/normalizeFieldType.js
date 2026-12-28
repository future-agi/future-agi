const NUMERIC_TYPES = new Set([
  "number",
  "float",
  "integer",
  "int",
  "decimal",
  "double",
  "numeric",
  "long",
]);

const DATE_TYPES = new Set(["date", "datetime", "timestamp"]);
const BOOLEAN_TYPES = new Set(["boolean", "bool"]);
const ARRAY_TYPES = new Set(["array", "list", "json"]);
const MAP_TYPES = new Set(["map", "object"]);

export const normalizeFieldType = (rawType, attributeTypes) => {
  if (!rawType) return "string";
  const t = String(rawType).toLowerCase();
  // The catalog uses json for a union of storage types, not just arrays.
  // Mixed scalars use the typed value picker so equality preserves each type.
  if (
    t === "json" &&
    Array.isArray(attributeTypes) &&
    attributeTypes.length > 1 &&
    attributeTypes.every((type) =>
      ["string", "number", "boolean"].includes(type),
    )
  )
    return "string";
  if (NUMERIC_TYPES.has(t)) return "number";
  if (DATE_TYPES.has(t)) return "date";
  if (BOOLEAN_TYPES.has(t)) return "boolean";
  if (ARRAY_TYPES.has(t)) return "array";
  if (MAP_TYPES.has(t)) return "map";
  return "string";
};
