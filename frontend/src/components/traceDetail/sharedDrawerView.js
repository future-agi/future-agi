import _ from "lodash";
import { TRACE_DRAWER_TAB_TYPE } from "src/api/project/saved-view-types";
import { DEFAULT_VIEW_CONFIG } from "./TraceDisplayPanel";

// The trace drawer's display for everyone in a project ("Set default for
// everyone"). It is stored as a project-visible saved view of its own tab
// type, never as a view of the trace list, whose config has another shape. The
// drawer's filter rows are part of `config.display`: `config.filters` holds
// list filters, and a row of any other shape is dropped from it on the way out.
//
// Each browser keeps the person's own drawer display and, beside it, the last
// shared default it took over. A newer shared default replaces the display
// only while the person has not changed it: it still is the built-in display
// or the shared default taken over last.

const VIEW_KEYS = [
  "viewMode",
  "spanTypeFilter",
  "visibleMetrics",
  "showAgentGraph",
  "filters",
];

/** A drawer display with every setting, the built-in ones for what is absent. */
export function completeDrawerView(view) {
  return {
    ...DEFAULT_VIEW_CONFIG,
    filters: [],
    ..._.omitBy(_.pick(view || {}, VIEW_KEYS), _.isNil),
  };
}

export const sameDrawerView = (a, b) =>
  _.isEqual(completeDrawerView(a), completeDrawerView(b));

/**
 * The project's shared drawer default, `{ at, view }`, or null. Every member
 * may set one, under their own name; the one set last counts.
 */
export function findSharedDrawerDefault(savedViews) {
  const shared = (savedViews || []).filter(
    (v) =>
      v?.tab_type === TRACE_DRAWER_TAB_TYPE &&
      v?.visibility === "project" &&
      v?.updated_at,
  );
  const latest = _.maxBy(shared, (v) => new Date(v.updated_at).getTime());
  if (!latest) return null;
  const display = latest.config?.display;
  return {
    at: latest.updated_at,
    view: completeDrawerView({
      ...display,
      // The server does not look inside `display`: a row the drawer cannot show
      // would break it for every member.
      filters: _.filter(
        display?.filters,
        (row) => _.isString(row?.field) && !_.isPlainObject(row.value),
      ),
    }),
  };
}

/** The person's own drawer display, as this browser stored it, or null. */
export function readOwnDrawerView(storageKey) {
  try {
    const raw = localStorage.getItem(storageKey);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

const takenOverKey = (projectId) => `trace-view-shared-default-${projectId}`;

export function readTakenOverDefault(projectId) {
  try {
    const raw = localStorage.getItem(takenOverKey(projectId));
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

export function rememberTakenOverDefault(projectId, shared) {
  try {
    localStorage.setItem(takenOverKey(projectId), JSON.stringify(shared));
  } catch {
    // Storage can be unavailable in restricted/private environments.
  }
}

/** Whether a shared default replaces the display this person has now. */
export function takesOverSharedDefault({ shared, takenOver, current }) {
  if (!shared || takenOver?.at === shared.at) return false;
  return sameDrawerView(current, takenOver?.view ?? DEFAULT_VIEW_CONFIG);
}
