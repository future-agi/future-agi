// The runs list keeps its period, search and page in the address, so Back
// from a run returns to the same list. Other parameters are left alone.

export const RUN_RANGES = [
  { value: "24h", label: "24 hours", days: 1, period: "the last 24 hours" },
  { value: "7d", label: "7 days", days: 7, period: "the last 7 days" },
  { value: "30d", label: "30 days", days: 30, period: "the last 30 days" },
  { value: "90d", label: "90 days", days: 90, period: "the last 90 days" },
  // Requests are kept for as long as the organization chose.
  { value: "all", label: "All", days: null, period: "all stored requests" },
];
export const DEFAULT_RANGE = "7d";
export const WIDEST_RANGE = "all";

export const rangeOf = (value) =>
  RUN_RANGES.find((range) => range.value === value);

const isTime = (value) => !Number.isNaN(Date.parse(value));

export function readRunsQuery(params) {
  const range = params.get("range");
  const page = Number(params.get("page"));
  const asOf = params.get("as_of");
  return {
    range: rangeOf(range) ? range : DEFAULT_RANGE,
    search: params.get("search") || "",
    page: Number.isSafeInteger(page) && page > 0 ? page : 1,
    // When the list was opened that this page belongs to. Page 1 opens a new
    // one, so it has none.
    asOf: page > 1 && isTime(asOf) ? asOf : "",
  };
}

export function updateRunsQuery(params, { asOf, ...patch }) {
  const next = new URLSearchParams(params);
  Object.entries(patch).forEach(([field, value]) =>
    next.set(field, String(value)),
  );
  if (asOf) next.set("as_of", asOf);
  const { range, search, page } = readRunsQuery(next);
  if (range === DEFAULT_RANGE) next.delete("range");
  if (!search) next.delete("search");
  if (page === 1) {
    next.delete("page");
    next.delete("as_of");
  }
  return next;
}
