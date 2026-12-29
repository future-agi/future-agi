import { isInsightsHubEnabled } from "src/sections/insights-hub/insightsHubFlag";
import { HUB_TABS, hubPath } from "src/sections/insights-hub/insightsHubLinks";
import { UNITS } from "./observePopulation";

// Hand-offs from the Observe views to Instant eval's Ask page (a question
// answered for every row in a view) and Insights (a report that finds the
// patterns), and between the two. Small context rides in
// the URL; row ids, which can run to thousands, ride in session storage under
// a short key so links stay short and survive a reload of the target page.
//
// With the Insights hub on, the hub is the only home of Ask and Reports, so a
// hand-off with no target opens the hub's tab; with it off, Observe's page.

export const HUB_TARGET = "hub";

const toHub = (target) =>
  target === HUB_TARGET || (target == null && isInsightsHubEnabled());

// A hand-off from an Observe view into the hub says where it came from, with
// a link back to that view (its filters and dates ride in its address), in
// the `{label, href, from}` shape the hub's Ask composer and New report show.
// A seed that already carries a way back keeps it.
const VIEW_TITLE = {
  traces: "Traces",
  spans: "Spans",
  sessions: "Sessions",
  users: "Users",
};

function withObserveBack(seed, unit) {
  if (seed?.back) return seed;
  let href = "";
  try {
    const { pathname = "", search = "" } = globalThis.location || {};
    href = `${pathname}${search}`;
  } catch {
    return seed;
  }
  if (!href.startsWith("/dashboard/observe/")) return seed;
  const title = VIEW_TITLE[unit] || VIEW_TITLE.traces;
  return {
    ...seed,
    back: { label: `Back to ${title}`, href, from: `From ${title}` },
  };
}
const PREFIX = "observe-handoff:";
export const INSIGHTS_NEW_PARAM = "new";
export const INSIGHTS_SEED_PARAM = "seed";
export const ASK_NEW_PARAM = "new";
export const ASK_SEED_PARAM = "seed";

const makeKey = () =>
  `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 8)}`;

// Hand-offs kept per tab. Entries are read again on a reload of the target
// page, so they aren't removed when read; the oldest go instead, and all but
// the new one when the storage is full (some hold thousands of ids).
export const KEEP_HANDOFFS = 10;

function handoffKeys(storage) {
  const keys = [];
  for (let i = 0; i < storage.length; i += 1) {
    const name = storage.key(i);
    if (name?.startsWith(PREFIX)) keys.push(name);
  }
  // Keys start with their time in base 36, so they sort oldest first.
  return keys.sort();
}

function pruneHandoffs(storage, keep) {
  const keys = handoffKeys(storage);
  keys.slice(0, Math.max(0, keys.length - keep)).forEach((name) => {
    storage.removeItem(name);
  });
}

export function stashHandoff(value) {
  const key = makeKey();
  const storage = globalThis.sessionStorage;
  try {
    if (!storage) return key;
    const raw = JSON.stringify(value);
    pruneHandoffs(storage, KEEP_HANDOFFS - 1);
    try {
      storage.setItem(PREFIX + key, raw);
    } catch {
      // Full: drop every older hand-off and try once more.
      pruneHandoffs(storage, 0);
      storage.setItem(PREFIX + key, raw);
    }
  } catch {
    // Storage unavailable: the target opens with the scope from the URL only.
  }
  return key;
}

export function readHandoff(key) {
  if (!key) return null;
  try {
    const raw = globalThis.sessionStorage?.getItem(PREFIX + key);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

/**
 * Open the "New report" flow in the Insights tab.
 *
 * seed: {
 *   unit: "traces" | "sessions" | "users",
 *   filters?: backend filters of the source view, its created_at window included,
 *   dateOption?: the view's date preset ("7D", "Today", …) or "Custom",
 *   window?: [isoStart, isoEnd], the window those filters carry,
 *   label?: human scope label ("Past 7D · 2 filters"),
 *   population?: [{id, time, user_id}]  // exact rows, e.g. every "No" answer
 *   sourceWindow?: [isoStart, isoEnd]    // the window a report read those rows
 *                                        // in: the new report reads each row
 *                                        // (a user's activity) within it too
 *   question?: string                    // a starting question for the report
 *   source?: string                      // "Instant eval: <question>"
 * }
 */
export function insightsReportLink(projectId, seed, { target } = {}) {
  const hub = toHub(target);
  const params = new URLSearchParams({ [INSIGHTS_NEW_PARAM]: "1" });
  params.set(
    INSIGHTS_SEED_PARAM,
    stashHandoff(hub ? withObserveBack(seed, seed?.unit) : seed),
  );
  const base = hub
    ? hubPath(projectId, HUB_TABS.REPORTS)
    : `/dashboard/observe/${projectId}/insights`;
  return `${base}?${params.toString()}`;
}

// The Observe tab bar entry a unit's rows come from. Spans live on the
// Traces view's Spans tab.
export const UNIT_TAB = {
  traces: "traces",
  spans: "spans",
  sessions: "sessions",
  users: "users",
};

/**
 * Open the Ask page (Instant eval) with a new question about rows of a view.
 * The tab bar keeps highlighting the view the rows came from.
 *
 * ask: {
 *   unit: "traces" | "spans" | "sessions" | "users",
 *   filters?: backend filters of the source view, its created_at window included,
 *   dateOption?: the view's date preset ("7D", "Today", …) or "Custom",
 *   window?: [isoStart, isoEnd], the window those filters carry,
 *   label?: human scope label ("Past 7D · 2 filters"),
 *   population?: [{id, time, user_id}],   // exact rows, when already known
 *   ids?: string[],                       // only these rows
 *   source?: string,                      // where the scope came from, when not a view
 *   questions?: [{question, answerType: "yes_no" | "category", categories?, definitions?}],
 * }
 */
export function askLink(projectId, ask, { target } = {}) {
  const unit = UNITS[ask?.unit] ? ask.unit : "traces";
  const hub = toHub(target);
  const seed = { ...ask, unit };
  const params = new URLSearchParams({
    [ASK_NEW_PARAM]: "1",
    [ASK_SEED_PARAM]: stashHandoff(hub ? withObserveBack(seed, unit) : seed),
    unit,
    // Only Observe's tab bar reads `tab`; the hub takes its tab from the path.
    ...(!hub && { tab: UNIT_TAB[unit] }),
  });
  const base = hub
    ? hubPath(projectId, HUB_TABS.ASK)
    : `/dashboard/observe/${projectId}/ask`;
  return `${base}?${params.toString()}`;
}
