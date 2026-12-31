import { isKeyExpired } from "../view/keyExpiry";

export const KEY_STATUSES = Object.freeze([
  { value: "active", label: "Active", role: "success" },
  { value: "disabled", label: "Disabled", role: "neutral" },
  { value: "expired", label: "Expired", role: "warning" },
]);

/** Expired wins over disabled: it says why the key stopped working. */
export const keyStatus = (row) => {
  if (isKeyExpired(row)) return "expired";
  return row.enabled === false ? "disabled" : "active";
};

/** The Workspace filter's value for a key that belongs to no workspace. */
export const ORGANIZATION_KEYS = "organization";

export const NO_FILTERS = Object.freeze({
  search: "",
  createdBy: "",
  status: "",
  workspace: "",
});

export const isFiltered = (filters) =>
  Object.keys(NO_FILTERS).some((name) => Boolean(filters[name]?.trim()));

/**
 * The list request. `created_by`, `status` and `workspace` are sent only once
 * the list offers them in `metadata.filter_options`, which is what shows their
 * filters.
 */
export const keyListParams = ({ filters, page, pageSize, sorting }) => ({
  search: filters.search.trim() || null,
  created_by: filters.createdBy || null,
  status: filters.status || null,
  workspace: filters.workspace || null,
  current_page_index: page,
  page_size: pageSize,
  sort_field: sorting[0]?.id || "created_at",
  sort_order: !sorting[0] || sorting[0].desc ? "desc" : "asc",
});
