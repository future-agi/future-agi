import { paths } from "src/routes/paths";

// Links into the Insights hub. The hub takes its tab from the path, never
// from a `tab=` query parameter.
//
// The hand-off builders in sections/projects/observeHandoff.js open the
// Observe copies of Ask and Insights by default; with `{ target: "hub" }`
// they open the hub's tab through hubPath.

export const HUB_TABS = Object.freeze({
  TOPICS: "topics",
  ASK: "ask",
  REPORTS: "reports",
});

// Voice (simulator) projects have no Insights reports: the Observe tab bar
// hides that tab for them (components/observe-tabs/ObserveTabBar.jsx).
// Topics sorts their calls like any other project's sessions.
export const SIMULATOR_SOURCE = "simulator";

export const isHubTab = (value) => Object.values(HUB_TABS).includes(value);

/**
 * The tabs a project's hub shows, in order. Topics needs its flag on; a
 * voice project has no Reports.
 */
export const hubTabsFor = (source, topics = false) => [
  ...(topics ? [HUB_TABS.TOPICS] : []),
  HUB_TABS.ASK,
  ...(source === SIMULATOR_SOURCE ? [] : [HUB_TABS.REPORTS]),
];

/**
 * A short word for what kind of project this is, shown beside its name in
 * the hub's project menu, or null when the source does not say.
 */
export const projectKindLabel = (source) =>
  source === SIMULATOR_SOURCE ? "Voice" : null;

/** The tab a project opens on when the link names none. */
// Topics where it is on; else Reports, or Ask on a voice project.
export const defaultHubTab = (source, topics = false) =>
  hubTabsFor(source, topics).find((tab) => tab !== HUB_TABS.ASK) ??
  HUB_TABS.ASK;

const DAY_MS = 24 * 60 * 60 * 1000;
// The periods the Topics tab offers, in days.
const TOPICS_PERIOD_DAYS = [1, 7, 14, 30];

/**
 * The query string a topic page hands back to the Topics tab: the topic's
 * lens, then the page's period as `days` and its filters as `cohort`, so the
 * overview opens on what the topic page showed. A topic page holds its
 * period as `start` and `end`; only a whole Topics period goes back.
 */
export function topicsTabSearch(lens, search = "") {
  const from = new URLSearchParams(search);
  const next = new URLSearchParams({ lens });
  let days = Number(from.get("days"));
  if (!TOPICS_PERIOD_DAYS.includes(days)) {
    days =
      (Date.parse(from.get("end")) - Date.parse(from.get("start"))) / DAY_MS;
  }
  if (TOPICS_PERIOD_DAYS.includes(days)) next.set("days", String(days));
  const cohort = from.get("cohort");
  if (cohort) next.set("cohort", cohort);
  return next.toString();
}

/**
 * The hub path for a project and tab. Without a tab it is the project's
 * root, which opens its default tab. Without a project it is the tab's
 * "pick a project" page.
 */
export function hubPath(projectId, tab) {
  if (!projectId) {
    return paths.dashboard.insightsHub.tab(null, tab || HUB_TABS.REPORTS);
  }
  if (!tab) return `${paths.dashboard.insightsHub.root}/${projectId}`;
  return paths.dashboard.insightsHub.tab(projectId, tab);
}
