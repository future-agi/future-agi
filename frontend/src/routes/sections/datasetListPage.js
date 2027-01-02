// L7c g1 (url:owned-elsewhere): the dataset list's `?page=` (0-based) past
// the last page opens the last page with a one-line notice, never an empty
// list under an impossible pager range. Pure.
import {
  readViewState,
  writeViewState,
} from "src/sections/common/ux/viewState";

export const LIST_URL_DEFAULTS = Object.freeze({
  q: "",
  sort: "updated_at:desc",
  page: 0,
  size: 25,
  f: "",
  group: "",
});

const SORT_FIELD_BY_COLUMN = Object.freeze({
  name: "name",
  numberOfDatapoints: "number_of_datapoints",
  numberOfExperiments: "number_of_experiments",
  lastExperiment: "last_experiment_at",
  baseline: "score_now",
  bestRun: "best_delta",
  createdAt: "created_at",
  updatedAt: "updated_at",
});
const COLUMN_BY_SORT_FIELD = Object.fromEntries(
  Object.entries(SORT_FIELD_BY_COLUMN).map(([c, f]) => [f, c]),
);

function sortingFromParam(param) {
  const [field, dir] = String(param ?? "").split(":");
  const id = COLUMN_BY_SORT_FIELD[field];
  return id ? [{ id, desc: dir !== "asc" }] : [];
}

function sortParamFrom(sorting) {
  const s = sorting?.[0];
  const field = s ? SORT_FIELD_BY_COLUMN[s.id] : null;
  return field ? `${field}:${s.desc ? "desc" : "asc"}` : "none";
}

/** The list query's args for a search string, aligned with useDatasetsList. */
export function listQueryArgs(search) {
  const view = readViewState(search, LIST_URL_DEFAULTS);
  const sorting = sortingFromParam(view.sort);
  return {
    page: view.page,
    pageSize: view.size,
    search: view.q || null,
    sortBy: sorting[0] ? sortParamFrom(sorting).split(":")[0] : null,
    sortOrder: sorting[0]?.desc ? "desc" : "asc",
    filters: view.f,
    groupBy: view.group,
  };
}

/**
 * null while the page is in range (or unknown); else the search string on
 * the last page and the notice. `totalPages` is the list answer's.
 */
export function pagePastEnd(search, totalPages) {
  const view = readViewState(search, LIST_URL_DEFAULTS);
  const page = Number(view.page);
  if (!Number.isFinite(page) || page === 0) return null;
  if (!Number.isFinite(totalPages) || totalPages < 0) return null;
  if (Number.isInteger(page) && page > 0 && page < totalPages) return null;
  const last =
    page > 0 && page < totalPages
      ? Math.floor(page)
      : page < 0
        ? 0
        : Math.max(0, totalPages - 1);
  const pages = Math.max(1, totalPages);
  return {
    search: writeViewState(search, { ...view, page: last }, LIST_URL_DEFAULTS),
    notice: `This list has ${pages} page${pages === 1 ? "" : "s"}, so it opened on page ${last + 1}.`,
  };
}
