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

// The tabs' names on screen. The third is called Insights, as the same
// screen is in a project's Observe tabs. Its key and addresses stay
// "reports", which is also what the code's comments call it.
export const HUB_TAB_LABELS = Object.freeze({
  [HUB_TABS.TOPICS]: "Topics",
  [HUB_TABS.ASK]: "Ask",
  [HUB_TABS.REPORTS]: "Insights",
});

// The source of a voice project. Voice projects have every hub tab: Topics
// sorts their calls and Reports reads them as traces, like any other
// project's units. Only the Observe tab bar keeps its own Insights tab from
// them (components/observe-tabs/ObserveTabBar.jsx).
export const SIMULATOR_SOURCE = "simulator";

export const isHubTab = (value) => Object.values(HUB_TABS).includes(value);

/**
 * The tabs a project's hub shows, in order: Topics (with its flag on), Ask
 * and Reports. Every project has the same tabs; `source` is unused, kept so
 * the callers need not change.
 */
export const hubTabsFor = (source, topics = false) => [
  ...(topics ? [HUB_TABS.TOPICS] : []),
  HUB_TABS.ASK,
  HUB_TABS.REPORTS,
];

// The word for each kind list_projects names a project by.
export const PROJECT_KIND_LABELS = Object.freeze({
  chat: "Chat",
  agent: "Agent",
  voice: "Voice",
});

/**
 * A short word for what kind of project this is, shown beside its name in
 * the hub's project menu and on its pick card: the server's kind, else Voice
 * for a simulator source, else null when neither says.
 */
export const projectKindLabel = (kind, source) => {
  if (Object.hasOwn(PROJECT_KIND_LABELS, kind)) {
    return PROJECT_KIND_LABELS[kind];
  }
  return source === SIMULATOR_SOURCE ? PROJECT_KIND_LABELS.voice : null;
};

/**
 * What one of the project's units is called in the hub's words: a call on
 * a voice project, a run on an agent, else a session (also with no project
 * picked, where All projects counts sessions).
 */
export const projectUnitWord = (kind, source) => {
  const label = projectKindLabel(kind, source);
  if (label === PROJECT_KIND_LABELS.voice) return "call";
  if (label === PROJECT_KIND_LABELS.agent) return "run";
  return "session";
};

/** The tab a project opens on when the link names none. */
// Topics where it is on, else Reports.
export const defaultHubTab = (source, topics = false) =>
  hubTabsFor(source, topics).find((tab) => tab !== HUB_TABS.ASK) ??
  HUB_TABS.ASK;

const DAY_MS = 24 * 60 * 60 * 1000;
// The periods the Topics tab offers, in days (Past 3M reads 90).
const TOPICS_PERIOD_DAYS = [1, 7, 14, 30, 90];

// A window that is today from midnight (UTC), or all of yesterday, reads
// back as the Topics tab names it: Today or Yesterday.
function calendarDay(start, end, now) {
  const today = Math.floor(now / DAY_MS) * DAY_MS;
  if (start === today && end > start && end <= today + DAY_MS) return "today";
  if (start === today - DAY_MS && end === today) return "yesterday";
  return null;
}

/**
 * The query string a topic page hands back to the Topics tab: the topic's
 * lens, then the page's period as `days` and its filters as `cohort`, so the
 * overview opens on what the topic page showed. A topic page holds its
 * period as `start` and `end`; one that is no Topics period goes back so.
 */
export function topicsTabSearch(lens, search = "", now = Date.now()) {
  const from = new URLSearchParams(search);
  const next = new URLSearchParams({ lens });
  const start = Date.parse(from.get("start"));
  const end = Date.parse(from.get("end"));
  let days = Number(from.get("days"));
  if (!TOPICS_PERIOD_DAYS.includes(days)) days = (end - start) / DAY_MS;
  const day = from.has("days") ? null : calendarDay(start, end, now);
  if (day) next.set("days", day);
  else if (TOPICS_PERIOD_DAYS.includes(days)) next.set("days", String(days));
  else if (start < end && !from.has("days")) {
    next.set("start", from.get("start"));
    next.set("end", from.get("end"));
  }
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
