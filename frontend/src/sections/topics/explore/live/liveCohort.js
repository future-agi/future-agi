import { useOutletContext } from "react-router-dom";
import { buildApiFilterFromPanelRow } from "src/api/contracts/filter-contract";

// Scoped to one viewer, workspace and project, in this tab's memory. Neither
// filter values nor panel rows are placed in links, history.state, localStorage
// or sessionStorage. A copied link, reload, workspace change or eviction must
// never silently broaden an investigation to every session.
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

// `carried`: the panel rows a switch from another project brought along
// ({rows, from}), in memory only. Topics takes them once, keeps the ones
// this project has, and says which it removed.
export function createLiveCohorts(
  projectId,
  workspaceId,
  userId,
  carried = null,
) {
  const saved = new Map();
  let carry = carried?.rows?.length ? carried : null;
  return {
    projectId,
    workspaceId,
    userId,
    peekCarried: () => carry,
    takeCarried() {
      const taken = carry;
      carry = null;
      return taken;
    },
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

// The store of the hub page shown last, so browser Back to it from Datasets or
// Tasks finds the selection its address names. One alone: another project's,
// workspace's or viewer's takes its place.
let kept = null;
export function keepLiveCohorts(store) {
  kept = store;
}

/**
 * The selections of a hub page: those it had when it was left, where it is
 * opened again, else none but the rows `carried` from another project.
 */
export function liveCohortsFor(projectId, workspaceId, userId, carried = null) {
  const again =
    !carried &&
    userId != null &&
    kept?.projectId === projectId &&
    kept.workspaceId === workspaceId &&
    kept.userId === userId;
  return again
    ? kept
    : createLiveCohorts(projectId, workspaceId, userId, carried);
}

/**
 * An address's query without its selection: "?period=7", or "". For a way
 * back that may be followed after a reload, when the selection is gone: it
 * opens everything, which the page that leads there has to say.
 */
export function withoutCohort(search) {
  const params = new URLSearchParams(search);
  params.delete("cohort");
  const query = params.toString();
  return query ? `?${query}` : "";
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
    store: current,
  };
}

/**
 * The project and selection a hub page shows now, kept from render to
 * render, so a project switch can carry the selection's rows to the next
 * project's store: same workspace and viewer only, never across them.
 */
export function carriedFrom(before, { projectId, workspaceId, userId }) {
  if (!before || before.projectId === projectId) return null;
  if (before.workspaceId !== workspaceId || before.userId !== userId)
    return null;
  const entry = before.cohort ? before.store?.get(before.cohort) : null;
  return entry?.rows?.length
    ? { rows: entry.rows, from: before.projectId }
    : null;
}
