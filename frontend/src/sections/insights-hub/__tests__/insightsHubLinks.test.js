import { describe, expect, it } from "vitest";
import { paths } from "src/routes/paths";
import {
  HUB_TABS,
  defaultHubTab,
  hubPath,
  hubTabsFor,
  isHubTab,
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
    expect(hubTabsFor("simulator", true)).toEqual([HUB_TABS.ASK]);
    expect(defaultHubTab("simulator", true)).toBe(HUB_TABS.ASK);
  });
});
