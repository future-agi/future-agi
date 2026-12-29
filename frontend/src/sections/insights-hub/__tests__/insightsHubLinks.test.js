import { describe, expect, it } from "vitest";
import { paths } from "src/routes/paths";
import {
  HUB_TAB_LABELS,
  HUB_TABS,
  PROJECT_KIND_LABELS,
  defaultHubTab,
  hubPath,
  hubTabsFor,
  isHubTab,
  projectKindLabel,
  projectUnitWord,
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

  it("gives voice projects Ask and Reports, and opens them on Reports like any project", () => {
    for (const source of ["simulator", "observe", undefined, null]) {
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

  it("names the third tab Insights and keeps its address", () => {
    expect(
      hubTabsFor("observe", true).map((tab) => HUB_TAB_LABELS[tab]),
    ).toEqual(["Topics", "Ask", "Insights"]);
    expect(HUB_TABS.REPORTS).toBe("reports");
  });

  it("puts Topics first, and opens on it, only with its flag on", () => {
    expect(hubTabsFor("observe", true)).toEqual(["topics", "ask", "reports"]);
    expect(defaultHubTab("observe", true)).toBe(HUB_TABS.TOPICS);
  });

  it("gives voice projects Topics, Ask and Reports with the Topics flag on, opening on Topics", () => {
    expect(hubTabsFor("simulator", true)).toEqual([
      HUB_TABS.TOPICS,
      HUB_TABS.ASK,
      HUB_TABS.REPORTS,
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
    const now = Date.parse("2026-12-14T23:30:00Z");
    expect(topicsTabSearch("want", `?${topicPage}`, now)).toBe(
      "lens=want&days=14&cohort=c1",
    );
    // A page left open past the hour still goes back to the past 14 days.
    const leftOpen = Date.parse("2026-12-15T01:05:00Z");
    expect(topicsTabSearch("want", `?${topicPage}`, leftOpen)).toBe(
      "lens=want&days=14&cohort=c1",
    );
    // Weeks on they are not the past 14 days: they go back by their dates.
    const weeksOn = Date.parse("2026-12-28T10:00:00Z");
    expect(topicsTabSearch("want", `?${topicPage}`, weeksOn)).toBe(
      "lens=want&start=2026-12-01T00%3A00%3A00.000Z&end=2026-12-15T00%3A00%3A00.000Z&cohort=c1",
    );
    // A ?days the page already holds wins over its start and end.
    expect(topicsTabSearch("short", "?days=30&start=x&end=y")).toBe(
      "lens=short&days=30",
    );
    // Past 3M goes back too.
    expect(topicsTabSearch("want", "?days=90")).toBe("lens=want&days=90");
    expect(topicsTabSearch("short", "")).toBe("lens=short");
    expect(topicsTabSearch("short")).toBe("lens=short");
  });

  it("hands Today and Yesterday back by name", () => {
    const now = Date.parse("2026-12-17T09:30:00Z");
    const today =
      "?start=2026-12-17T00:00:00.000Z&end=2026-12-17T09:30:00.000Z";
    expect(topicsTabSearch("want", today, now)).toBe("lens=want&days=today");
    const yesterday =
      "?start=2026-12-16T00:00:00.000Z&end=2026-12-17T00:00:00.000Z";
    expect(topicsTabSearch("want", yesterday, now)).toBe(
      "lens=want&days=yesterday",
    );
  });

  it("hands back by its dates a period the Topics tab does not offer", () => {
    expect(topicsTabSearch("want", "?days=5")).toBe("lens=want");
    expect(
      topicsTabSearch(
        "want",
        "?start=2026-12-01T00:00:00.000Z&end=2026-12-04T00:00:00.000Z",
      ),
    ).toBe(
      "lens=want&start=2026-12-01T00%3A00%3A00.000Z&end=2026-12-04T00%3A00%3A00.000Z",
    );
    expect(
      topicsTabSearch(
        "want",
        "?start=2026-12-07T10:00:00.000Z&end=2026-12-08T10:00:00.000Z",
        Date.parse("2026-12-08T09:30:00Z"),
      ),
    ).toBe("lens=want&days=1");
    expect(topicsTabSearch("want", "?start=bad&end=2026-12-08")).toBe(
      "lens=want",
    );
  });

  it("calls a voice project's units calls, an agent's runs, and others sessions", () => {
    expect(projectUnitWord("voice", "simulator")).toBe("call");
    expect(projectUnitWord(null, "simulator")).toBe("call");
    expect(projectUnitWord("agent", "observe")).toBe("run");
    expect(projectUnitWord("chat", "observe")).toBe("session");
    expect(projectUnitWord(undefined, undefined)).toBe("session");
  });

  it("names each kind the server gives", () => {
    expect(PROJECT_KIND_LABELS).toEqual({
      chat: "Chat",
      agent: "Agent",
      voice: "Voice",
    });
    expect(projectKindLabel("chat", "prototype")).toBe("Chat");
    expect(projectKindLabel("agent", "prototype")).toBe("Agent");
    expect(projectKindLabel("voice", "simulator")).toBe("Voice");
    // The server's kind wins over the source.
    expect(projectKindLabel("chat", "simulator")).toBe("Chat");
  });

  it("falls back to Voice for a simulator source, and nothing it cannot tell", () => {
    for (const kind of [null, undefined, "", "robot", "toString"]) {
      expect(projectKindLabel(kind, "simulator")).toBe("Voice");
    }
    for (const source of ["observe", "prototype", undefined, null, ""]) {
      expect(projectKindLabel(null, source)).toBeNull();
      expect(projectKindLabel("constructor", source)).toBeNull();
    }
    expect(projectKindLabel()).toBeNull();
  });
});
