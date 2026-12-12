import { HUB_TABS, hubPath } from "src/sections/insights-hub/insightsHubLinks";
import { UNITS } from "./observePopulation";

// Hand-offs from the Observe views to Instant eval's Ask page (a question
// answered for every row in a view) and Insights (a report that finds the
// patterns), and between the two. Small context rides in
// the URL; row ids, which can run to thousands, ride in session storage under
// a short key so links stay short and survive a reload of the target page.
//
// Both builders open the Observe tabs. A hand-off that starts in the Insights
// hub passes `{ target: "hub" }` to open the hub's Ask or Reports tab with the
// same seed instead, so it stays in the hub.

const PREFIX = "observe-handoff:";
export const HUB_TARGET = "hub";
export const INSIGHTS_NEW_PARAM = "new";
export const INSIGHTS_SEED_PARAM = "seed";
export const ASK_NEW_PARAM = "new";
export const ASK_SEED_PARAM = "seed";
// The `source` of a seed handed over from a change explanation.
export const WHY_SEED_SOURCE = "Change explanation";

/** Whether a hand-off seed came from a change explanation. */
export const isWhySeed = (seed) => seed?.source === WHY_SEED_SOURCE;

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
 * A seed's way back to where it started, `{label, href, from}`, or null.
 * `label` is the link's words ("Back to topic"), `href` an in-app path and
 * `from` the line that says where the seed came from ("From topic: Refunds").
 * Only an in-app path is kept.
 */
export function handoffBack(seed) {
  const back = seed?.back;
  if (!back || typeof back.label !== "string" || !back.label.trim())
    return null;
  const { href } = back;
  if (typeof href !== "string" || !href.startsWith("/") || href.startsWith("//"))
    return null;
  return {
    label: back.label,
    href,
    from: typeof back.from === "string" ? back.from : "",
  };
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
 *   question?: string                    // a starting question for the report
 *   source?: string                      // "Instant eval: <question>"
 *   back?: {label, href, from}           // the way back (see handoffBack)
 * }
 * `{ target: "hub" }` opens the Insights hub's Reports tab instead.
 */
export function insightsReportLink(projectId, seed, { target } = {}) {
  const params = new URLSearchParams({ [INSIGHTS_NEW_PARAM]: "1" });
  params.set(INSIGHTS_SEED_PARAM, stashHandoff(seed));
  const base =
    target === HUB_TARGET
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
 *   back?: {label, href, from},           // the way back (see handoffBack)
 * }
 * `{ target: "hub" }` opens the Insights hub's Ask tab instead, with the
 * same params (the hub reads no `tab`, which Ask still writes there).
 */
export function askLink(projectId, ask, { target } = {}) {
  const unit = UNITS[ask?.unit] ? ask.unit : "traces";
  const params = new URLSearchParams({
    [ASK_NEW_PARAM]: "1",
    [ASK_SEED_PARAM]: stashHandoff({ ...ask, unit }),
    unit,
    tab: UNIT_TAB[unit],
  });
  const base =
    target === HUB_TARGET
      ? hubPath(projectId, HUB_TABS.ASK)
      : `/dashboard/observe/${projectId}/ask`;
  return `${base}?${params.toString()}`;
}
