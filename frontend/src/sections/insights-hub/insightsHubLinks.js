import { paths } from "src/routes/paths";

// Links into the Insights hub. The hub takes its tab from the path, never
// from a `tab=` query parameter.
//
// The hand-off builders in sections/projects/observeHandoff.js open the
// Observe copies of Ask and Insights by default; a hand-off that starts in
// the hub passes them `{ target: "hub" }`, which builds its path here.

export const HUB_TABS = Object.freeze({
  ASK: "ask",
  REPORTS: "reports",
});

// Voice (simulator) projects have no Insights reports: the Observe tab bar
// hides that tab for them (components/observe-tabs/ObserveTabBar.jsx).
export const SIMULATOR_SOURCE = "simulator";

export const isHubTab = (value) => Object.values(HUB_TABS).includes(value);

/** The tabs a project's hub shows, in order. */
export const hubTabsFor = (source) =>
  source === SIMULATOR_SOURCE
    ? [HUB_TABS.ASK]
    : [HUB_TABS.ASK, HUB_TABS.REPORTS];

/** The tab a project opens on when the link names none. */
export const defaultHubTab = (source) =>
  source === SIMULATOR_SOURCE ? HUB_TABS.ASK : HUB_TABS.REPORTS;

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
