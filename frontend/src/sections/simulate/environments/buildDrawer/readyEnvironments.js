import { useMemo } from "react";
import { useHarnessReleases } from "src/api/harness/releases";

/*
  Ready environments: the sealed environment releases this workspace may use, read from
  the release API (environment-releases.md §7.6). Each release carries a catalogue block
  sealed from its package (title, first sentence, seeded records, attached apps, example
  requests); a release sealed before that block existed shows its name and its tools.
*/

const TYPE_LABEL = { voice: "Voice", chat: "Chat" };

// Short catalogue copy for the cards; the World tab retains the sealed description.
const CARD_SUMMARIES = {
  banking: "Manage cards, transfers and disputes",
  clinic_scheduling: "Book or reschedule a clinic appointment",
  hr: "Resolve employee requests and leave queries",
  internal_it: "Resolve device, access and support requests",
  internal_knowledge: "Find answers in company policies and documents",
  retail: "Resolve order issues, returns and exchanges",
  saas_subscriptions: "Manage subscriptions, invoices and billing",
  sales_intake: "Qualify leads and arrange sales follow-ups",
  service_scheduling: "Book or reschedule a service appointment",
};

// Gmail, Drive, Slack and Calendar capabilities are named for the official MCP server they
// mirror; the card names the app.
const APP_LABEL = {
  gmail_inbox_triage: "Gmail",
  drive_policy_search: "Google Drive",
  slack_channel_digest: "Slack",
  calendar_scheduling_desk: "Google Calendar",
};
export const appLabelOf = (app) =>
  APP_LABEL[app.capability] ||
  String(app.server || app.capability).replace(/ MCP server.*$/, "");

const titleOf = (name) =>
  name.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());

// The suite a ready environment is used with: its base suite, the one sealed with it.
const baseSuiteOf = (suites = []) => {
  // The API orders revisions oldest first. Always use the latest base suite,
  // including a newer unlocked revision; an older lock must not mask new content.
  const latest = [...suites].reverse();
  return (
    latest.find((s) => s.name.endsWith("_base")) ||
    latest.find((s) => s.origins && s.origins.base === s.scenario_count) ||
    latest[0] ||
    null
  );
};

/** One release as the drawer's cards, browser and panel read it; null without a suite. */
export function readyEnvironmentFrom(release) {
  const suite = baseSuiteOf(release.suites);
  if (!suite) return null;
  const catalogue = release.catalogue || null;
  const type = catalogue?.channel === "voice" ? "voice" : "chat";
  const records = catalogue?.records || {};
  const apps = catalogue?.apps || [];
  // A private copy reads as the world it was made from (env-world-customize).
  const source = release.derived_from || null;
  const sourceTitle = source ? source.title || titleOf(source.name) : null;
  return {
    id: release.id,
    name: sourceTitle
      ? `${sourceTitle} · copy`
      : catalogue?.title || titleOf(release.name),
    copyOf: sourceTitle,
    releaseName: release.name,
    digest: release.digest,
    system: release.system,
    tagline: catalogue?.summary || "",
    cardTagline:
      (release.system && CARD_SUMMARIES[release.name]) ||
      catalogue?.summary ||
      "",
    type,
    typeLabel: TYPE_LABEL[type],
    // The browser filters and groups by domain; a release is its own domain.
    domain: release.name,
    domainLabel: catalogue?.title || titleOf(release.name),
    tools: release.tools.length,
    tables: Object.keys(records).length,
    toolList: release.tools,
    rules: release.policy?.agent_rules || [],
    parameters: release.policy?.parameters || [],
    records,
    // Null when the release was sealed without catalogue metadata (a private copy is): its
    // rows aren't counted, so none are claimed.
    recordCount: catalogue?.records
      ? Object.values(records).reduce((n, c) => n + c, 0)
      : null,
    apps: apps.map((app) => ({ ...app, label: appLabelOf(app) })),
    exampleRequests: catalogue?.example_requests || [],
    suite,
    scenarioCount: suite.scenario_count,
    lock: suite.lock || null,
    popularity: 0,
    release,
  };
}

/** The ready environments, system releases first, then by name. */
export function useReadyEnvironments({ enabled = true } = {}) {
  const query = useHarnessReleases({ enabled });
  const worlds = useMemo(
    () =>
      (query.data || [])
        .map(readyEnvironmentFrom)
        .filter(Boolean)
        .sort(
          (a, b) =>
            Number(b.system) - Number(a.system) || a.name.localeCompare(b.name),
        ),
    [query.data],
  );
  return {
    worlds,
    isLoading: query.isLoading,
    isLoaded: Boolean(query.data),
    // Only when there is no list to show: one read before stays up.
    error: query.data ? null : query.error,
    refetch: query.refetch,
  };
}
