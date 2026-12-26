import { useOutletContext } from "react-router-dom";
import { buildApiFilterFromPanelRow } from "src/api/contracts/filter-contract";

// Scoped to one mounted workspace and project. Neither filter values nor panel
// rows are placed in links, history.state, localStorage or sessionStorage.
// A copied link, reload, workspace change or eviction must never silently
// broaden an investigation to every session.
const EMPTY = Object.freeze([]);
const NONE = Object.freeze({ rows: EMPTY, filters: EMPTY });
const KEEP = 12;

// Query cache keys can appear in diagnostics. Keep the values in the read
// closure only. A WeakMap lets the scope leave memory with the panel rows.
const keys = new WeakMap();
export function cohortCacheParams(params, filters = params.filters) {
  const id = keys.get(filters);
  if (!id) return params;
  const key = { ...params, cohort: id };
  delete key.filters;
  return key;
}

function token() {
  const bytes = globalThis.crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (n) => n.toString(16).padStart(2, "0")).join("");
}

export function createLiveCohorts(projectId, workspaceId, userId) {
  const saved = new Map();
  return {
    projectId,
    workspaceId,
    userId,
    save(rows) {
      if (!rows?.length) return null;
      // The panel can continue editing its drafts after applying. Keep the
      // submitted values independent of future edits, including arrays.
      const snapshot = structuredClone(rows);
      const filters = snapshot.map(buildApiFilterFromPanelRow);
      if (filters.some((item) => !item.column_id))
        throw new Error("Missing filter property");
      const id = token();
      keys.set(filters, id);
      saved.set(id, { rows: snapshot, filters });
      if (saved.size > KEEP) saved.delete(saved.keys().next().value);
      return id;
    },
    get: (id) => saved.get(id),
  };
}

export function useLiveCohort(projectId, cohort) {
  const outlet = useOutletContext();
  const store = outlet?.liveCohorts;
  const current = projectId && store?.projectId === projectId ? store : null;
  const entry = cohort == null ? NONE : current?.get(cohort);
  return {
    missing: !entry,
    rows: entry?.rows ?? EMPTY,
    filters: entry?.filters ?? EMPTY,
    save: current?.save,
  };
}
