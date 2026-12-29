export const OBSERVE_FILTER_SOURCES = ["traces", "sessions", "users"];

// Sources accepted by DashboardFilterValuesQuerySerializer (plus "dataset",
// which TraceFilterPanel maps to "dataset_column" before calling the API).
export const REMOTE_FILTER_VALUE_SOURCES = new Set([
  "traces",
  "spans",
  "sessions",
  "users",
  "voice_calls",
  "prompts",
  "datasets",
  "dataset",
  "dataset_column",
  "simulation",
  "both",
  "all",
]);

// Schema-driven panels (components/filter, Observe project list) carry their
// own options; the dashboard filter_values API only accepts the sources above
// and defaults an omitted source to "traces".
export function readsRemoteFilterValues(source) {
  if (source === undefined) return true;
  return REMOTE_FILTER_VALUE_SOURCES.has(source);
}

export function usesFreeTextValue(fieldType, source) {
  if (fieldType === "text") return true;
  return fieldType === "string" && !OBSERVE_FILTER_SOURCES.includes(source);
}

export function getPickerOptionValue(
  option,
  { preserveWhitespace = false } = {},
) {
  let value;
  if (
    typeof option === "string" ||
    typeof option === "number" ||
    typeof option === "boolean"
  ) {
    value = option;
  } else {
    value = option?.value ?? option?.label ?? "";
  }
  // Stored categorical choices use exact membership; their display labels
  // may omit whitespace that must remain in the selected value.
  return typeof value === "string" && !preserveWhitespace
    ? value.trim()
    : value;
}

/** How many sessions carry an option this week, when its read says (a
 * whole number); null otherwise. */
export function getPickerOptionCount(option) {
  const count = option && typeof option === "object" ? option.count : null;
  return Number.isInteger(count) && count >= 0 ? count : null;
}

/** Whether an option's count is an estimate (its read sampled): the
 * picker then shows it as about that many. */
export function isPickerOptionCountApprox(option) {
  return Boolean(
    option && typeof option === "object" && option.countApprox === true,
  );
}

export function getPickerOptionType(option) {
  if (!option || typeof option !== "object") return undefined;
  return ["string", "number", "boolean", "array", "map", "json"].includes(
    option.type,
  )
    ? option.type
    : undefined;
}

export function getPickerValueIdentity(value, storageType) {
  return `${storageType || ""}:${typeof value}:${JSON.stringify(value)}`;
}

export function getPickerOptionLabel(option) {
  if (
    typeof option === "string" ||
    typeof option === "number" ||
    typeof option === "boolean"
  ) {
    return String(option);
  }
  return option?.label ?? option?.value ?? "";
}

export function getPickerOptionSecondaryLabel(
  option,
  { showType = false } = {},
) {
  if (typeof option === "string") return "";
  const label = getPickerOptionLabel(option);
  const email = option?.email || option?.description || "";
  // Presentation only: typed values keep their original value, search text,
  // and selection identity. Always label typed custom options so collisions
  // remain distinguishable even when the other type is on another page.
  return [
    email && email !== label ? email : "",
    showType ? getPickerOptionType(option) : "",
  ]
    .filter(Boolean)
    .join(" · ");
}

export function getPickerOptionSearchText(option) {
  if (
    typeof option === "string" ||
    typeof option === "number" ||
    typeof option === "boolean"
  ) {
    return String(option);
  }
  return [
    option?.label,
    option?.name,
    option?.email,
    option?.description,
    option?.value,
  ]
    .filter((value) => value !== undefined && value !== null && value !== "")
    .map(String)
    .join(" ");
}

export function getPickerOptionExactMatches(option) {
  if (
    typeof option === "string" ||
    typeof option === "number" ||
    typeof option === "boolean"
  ) {
    return [String(option)];
  }
  return [
    option?.value,
    option?.label,
    option?.name,
    option?.email,
    option?.description,
  ]
    .filter((value) => value !== undefined && value !== null && value !== "")
    .map(String);
}

export function normalizePickerValues(
  values,
  { preserveWhitespace = false } = {},
) {
  const rawValues = Array.isArray(values)
    ? values
    : values !== undefined && values !== null && values !== ""
      ? [values]
      : [];
  const cleanValues = rawValues
    .map((item) => getPickerOptionValue(item, { preserveWhitespace }))
    .filter(
      (item) =>
        (typeof item === "string" && item.length > 0) ||
        typeof item === "boolean" ||
        (typeof item === "number" && Number.isFinite(item)),
    );
  const byIdentity = new Map();
  for (const item of cleanValues) {
    byIdentity.set(`${typeof item}:${JSON.stringify(item)}`, item);
  }
  return Array.from(byIdentity.values());
}
