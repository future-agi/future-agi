import { describe, expect, it } from "vitest";
import { paths } from "src/routes/paths";
import {
  HUB_TABS,
  defaultHubTab,
  hubPath,
  hubTabsFor,
  isHubTab,
  projectKindLabel,
  topicsTabSearch,
} from "../insightsHubLinks";

describe("Insights hub links", () => {
  it("builds project, tab and pick-a-project paths", () => {
    expect(hubPath("p1", HUB_TABS.ASK)).toBe("/dashboard/insights/p1/ask");
    expect(hubPath("p1", HUB_TABS.REPORTS)).toBe(
      "/dashboard/insights/p1/reports",
    );
    expect(hubPath("p1")).toBe("/dashboard/insights/p1");
    expect(hubPath(null, HUB_TABS.ASK)).toBe("/dashboard/insights/ask");
    expect(hubPath(null)).toBe("/dashboard/insights/reports");
  });

  it("lives under its own paths key, apart from the Observe Insights tab", () => {
    expect(paths.dashboard.insightsHub.root).toBe("/dashboard/insights");
    expect(paths.dashboard.insightsHub.tab("p1", "reports")).toBe(
      "/dashboard/insights/p1/reports",
    );
    expect(paths.dashboard.insightsHub.topic("p1", "intent", "t9")).toBe(
      "/dashboard/insights/p1/topics/intent/t9",
    );
    expect(paths.dashboard.insights).toBeUndefined();
    // The Tracing nav item lights up for every path under Observe.
    const { root } = paths.dashboard.insightsHub;
    expect(root.startsWith(paths.dashboard.observe)).toBe(false);
  });

  it("gives voice projects Ask only, and opens other projects on Reports", () => {
    expect(hubTabsFor("simulator")).toEqual([HUB_TABS.ASK]);
    expect(defaultHubTab("simulator")).toBe(HUB_TABS.ASK);
    for (const source of ["observe", undefined, null]) {
      expect(hubTabsFor(source)).toEqual([HUB_TABS.ASK, HUB_TABS.REPORTS]);
      expect(defaultHubTab(source)).toBe(HUB_TABS.REPORTS);
    }
  });

  it("knows its tab segments", () => {
    expect(isHubTab("ask")).toBe(true);
    expect(isHubTab("reports")).toBe(true);
    expect(isHubTab("insights")).toBe(false);
    expect(isHubTab("p1")).toBe(false);
  });

  it("puts Topics first, and opens on it, only with its flag on", () => {
    expect(hubTabsFor("observe", true)).toEqual(["topics", "ask", "reports"]);
    expect(defaultHubTab("observe", true)).toBe(HUB_TABS.TOPICS);
  });

  it("gives voice projects Topics and Ask with the Topics flag on, still no Reports", () => {
    expect(hubTabsFor("simulator", true)).toEqual([
      HUB_TABS.TOPICS,
      HUB_TABS.ASK,
    ]);
    expect(defaultHubTab("simulator", true)).toBe(HUB_TABS.TOPICS);
  });

  it("hands a topic page's lens, period and filters back to the Topics tab", () => {
    const topicPage = new URLSearchParams({
      source: "live",
      measure: "resolution_rate",
      start: "2026-12-01T00:00:00.000Z",
      end: "2026-12-15T00:00:00.000Z",
      compare: "prev7",
      cohort: "c1",
      example: "u1",
    });
    expect(topicsTabSearch("want", `?${topicPage}`)).toBe(
      "lens=want&days=14&cohort=c1",
    );
    // A ?days the page already holds wins over its start and end.
    expect(topicsTabSearch("short", "?days=30&start=x&end=y")).toBe(
      "lens=short&days=30",
    );
    expect(topicsTabSearch("short", "")).toBe("lens=short");
    expect(topicsTabSearch("short")).toBe("lens=short");
  });

  it("leaves out a period the Topics tab does not offer", () => {
    expect(topicsTabSearch("want", "?days=5")).toBe("lens=want");
    expect(
      topicsTabSearch(
        "want",
        "?start=2026-12-01T00:00:00.000Z&end=2026-12-04T00:00:00.000Z",
      ),
    ).toBe("lens=want");
    expect(
      topicsTabSearch(
        "want",
        "?start=2026-12-07T00:00:00.000Z&end=2026-12-08T00:00:00.000Z",
      ),
    ).toBe("lens=want&days=1");
    expect(topicsTabSearch("want", "?start=bad&end=2026-12-08")).toBe(
      "lens=want",
    );
  });

  it("names a voice project's kind and nothing for a source it cannot tell", () => {
    expect(projectKindLabel("simulator")).toBe("Voice");
    for (const source of ["observe", undefined, null, ""]) {
      expect(projectKindLabel(source)).toBeNull();
    }
  });
});
