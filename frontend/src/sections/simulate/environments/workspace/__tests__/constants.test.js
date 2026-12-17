import { describe, it, expect } from "vitest";

import {
  WORKSPACE_TABS,
  WORKSPACE_TAB_GROUPS,
  WORKSPACE_SUB_TAB_LABEL,
  GAP_AREA_TO_TAB,
  WORKSPACE_COPY,
} from "../workspace.constants";

describe("workspace tab constants", () => {
  it("declares the tabs in rail order with Overview first and Settings last", () => {
    expect(WORKSPACE_TABS.map((t) => t.id)).toEqual([
      "overview",
      "world",
      "contract",
      "actors",
      "composition",
      "scenarios",
      "evals",
      "runs",
      "improvements",
      "rl-training",
      "versions",
      "settings",
    ]);
  });

  it("gives every tab a label and an icon", () => {
    WORKSPACE_TABS.forEach((tab) => {
      expect(typeof tab.label).toBe("string");
      expect(tab.label.length).toBeGreaterThan(0);
      expect(typeof tab.icon).toBe("string");
      expect(tab.icon.length).toBeGreaterThan(0);
    });
  });

  it("labels the World & tools tab and gives no tab a hover hint", () => {
    const world = WORKSPACE_TABS.find((t) => t.id === "world");
    expect(world.label).toBe("World & tools");
    WORKSPACE_TABS.forEach((tab) => expect(tab.hint).toBeUndefined());
  });

  it("groups the rail as Overview, World, Scenarios, Evaluations, Runs and History", () => {
    expect(WORKSPACE_TAB_GROUPS.map((g) => g.label)).toEqual([
      "Overview",
      "World",
      "Scenarios",
      "Evaluations",
      "Runs",
      "History",
    ]);
    expect(WORKSPACE_TAB_GROUPS.find((g) => g.id === "setup").children).toEqual(
      ["world", "contract", "actors", "composition"],
    );
    expect(WORKSPACE_TAB_GROUPS.find((g) => g.id === "runs").children).toEqual([
      "runs",
      "improvements",
      "rl-training",
    ]);
    expect(WORKSPACE_SUB_TAB_LABEL.runs).toBe("Simulations");
    expect(WORKSPACE_SUB_TAB_LABEL["rl-training"]).toBe("Training runs");
  });

  it("puts every view in one group, except Settings", () => {
    const grouped = WORKSPACE_TAB_GROUPS.flatMap((g) => g.children);
    expect(new Set(grouped).size).toBe(grouped.length);
    expect(
      WORKSPACE_TABS.map((t) => t.id).filter((id) => !grouped.includes(id)),
    ).toEqual(["settings"]);
  });

  it("badges the counted tabs with their state key", () => {
    const badged = WORKSPACE_TABS.filter((t) => t.badge);
    expect(badged.map((t) => t.badge)).toEqual([
      "scenarios",
      "evals",
      "runs",
      "improvements",
      "rlRuns",
    ]);
  });
});

describe("setup-gap to tab mapping", () => {
  it("routes contract gaps to Contract, grading gaps to Evaluations and tool gaps to World & tools", () => {
    expect(GAP_AREA_TO_TAB).toEqual({
      Contract: "contract",
      Grading: "evals",
      Tools: "world",
    });
  });

  it("only maps gaps onto tabs the workspace actually renders", () => {
    const tabIds = WORKSPACE_TABS.map((t) => t.id);
    Object.values(GAP_AREA_TO_TAB).forEach((tabId) => {
      expect(tabIds).toContain(tabId);
    });
  });
});

describe("workspace copy", () => {
  it("exposes the header, menu and empty-state strings", () => {
    ["back", "live", "run", "moreActions", "fork", "forkHint"].forEach(
      (key) => {
        expect(typeof WORKSPACE_COPY[key]).toBe("string");
        expect(WORKSPACE_COPY[key].length).toBeGreaterThan(0);
      },
    );
    ["title", "body", "action"].forEach((key) => {
      expect(typeof WORKSPACE_COPY.notFound[key]).toBe("string");
    });
  });
});
