// The runs list keeps its period, search and page in the address, so Back
// from a run returns to the same list. Other parameters are left alone.

export const RUN_RANGES = [
  { value: "24h", label: "24 hours", days: 1 },
  { value: "7d", label: "7 days", days: 7 },
  { value: "30d", label: "30 days", days: 30 },
  { value: "90d", label: "90 days", days: 90 },
];
export const DEFAULT_RANGE = "7d";
export const WIDEST_RANGE = "90d";

export const rangeOf = (value) =>
  RUN_RANGES.find((range) => range.value === value);

export function readRunsQuery(params) {
  const range = params.get("range");
  const page = Number(params.get("page"));
  return {
    range: rangeOf(range) ? range : DEFAULT_RANGE,
    search: params.get("search") || "",
    page: Number.isSafeInteger(page) && page > 0 ? page : 1,
  };
}

export function updateRunsQuery(params, patch) {
  const next = new URLSearchParams(params);
  Object.entries(patch).forEach(([field, value]) =>
    next.set(field, String(value)),
  );
  const { range, search, page } = readRunsQuery(next);
  if (range === DEFAULT_RANGE) next.delete("range");
  if (!search) next.delete("search");
  if (page === 1) next.delete("page");
  return next;
}
