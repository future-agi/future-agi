import { HUB_TABS, projectKindLabel } from "./insightsHubLinks";

// The pick page's cards: their order and their tips, as the design has them.

const TAB_LABEL = {
  [HUB_TABS.TOPICS]: "Topics",
  [HUB_TABS.ASK]: "Ask",
  [HUB_TABS.REPORTS]: "Reports",
};

/**
 * A pick card's tip, as the design words it: the tab and project it opens,
 * and what the project is (its description, else its kind).
 */
export function pickTip(project, tab) {
  const about =
    String(project.description || "").trim() ||
    projectKindLabel(project.kind, project.source);
  const tabLabel = TAB_LABEL[tab] || "Insights";
  return `Open ${tabLabel} for ${project.name}${about ? ` · ${about}` : ""}`;
}

/**
 * The cards largest first, as All projects lists them: by what Topics
 * counted this week, else the traces of the past 30 days. Ties keep the
 * list's order.
 */
export function pickOrder(projects, headlines) {
  const size = (project) =>
    headlines?.get(String(project.id))?.total?.count ??
    project.last_30_days_vol ??
    0;
  return [...projects].sort((a, b) => size(b) - size(a));
}
