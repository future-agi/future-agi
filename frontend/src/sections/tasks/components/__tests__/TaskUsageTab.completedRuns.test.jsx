import React from "react";
import {
  afterAll,
  afterEach,
  beforeAll,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import { formatTraceTimestamp } from "src/utils/format-time";
import TaskUsageTab from "../TaskUsageTab";
import { specificity } from "./taskPageComputedStyle";

const run = vi.hoisted(() => ({
  id: "run-1",
  eval_name: "Greeting check",
  status: "success",
  result: "Failed",
  score: 0,
  created_at: "2026-11-28T00:23:09-08:00",
}));

vi.mock("../../hooks/useTaskUsage", () => ({
  useTaskUsageChart: () => ({
    data: { stats: { runs_period: 1 }, chart: [], evals: [] },
  }),
  useTaskUsageLogs: () => ({ data: { results: [run], count: 1 } }),
}));
vi.mock("src/sections/evals/components/UsageChart", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/DatasetTestMode", () => ({
  JsonValueTree: () => null,
}));
vi.mock("../TaskRunTraceDrawer", () => ({ default: () => null }));
vi.mock("@monaco-editor/react", () => ({ default: () => null }));

function mediaApplies(query, width) {
  const min = query.match(/min-width:\s*([\d.]+)px/);
  const max = query.match(/max-width:\s*([\d.]+)px/);
  return (!min || width >= Number(min[1])) && (!max || width <= Number(max[1]));
}

function mountAt(width) {
  vi.stubGlobal("matchMedia", (query) => ({
    matches: mediaApplies(query, width),
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
  render(<TaskUsageTab taskId="task-1" />);
}

// jsdom does not calculate layout or evaluate viewport rules. Read the actual
// picker's emitted declarations without assuming the width of any glyphs.
function declaredAt(element, property, width) {
  let value = "";
  let rank = -1;
  const visit = (rules) => {
    for (const rule of rules) {
      const selector = rule.selectorText;
      if (selector && !selector.includes(":") && element.matches(selector)) {
        const declared = rule.style.getPropertyValue(property);
        const nextRank = specificity(selector);
        if (declared && nextRank >= rank) {
          value = declared;
          rank = nextRank;
        }
      }
      if (rule.media && mediaApplies(rule.media.mediaText, width)) {
        visit(rule.cssRules);
      }
    }
  };
  for (const sheet of document.styleSheets) visit(sheet.cssRules);
  return value;
}

const createdAt = new Date(run.created_at);
const getRunTime = (scope) => scope.getByText(formatTraceTimestamp(createdAt));

describe("task Usage runs", () => {
  beforeAll(() => vi.stubEnv("TZ", "UTC"));
  afterAll(() => vi.unstubAllEnvs());
  afterEach(() => vi.unstubAllGlobals());

  it("fits the eval name, result and timestamp in one selectable cell at 390px", async () => {
    mountAt(390);
    const name = await screen.findByText(run.eval_name);
    const row = within(name.closest('[role="row"]'));
    const cells = row.getAllByRole("cell");
    expect(cells).toHaveLength(1);
    const compact = within(cells[0]);
    expect(compact.getByText(run.eval_name)).toBeVisible();
    expect(compact.getByText("Result")).toBeVisible();
    expect(compact.getByText(run.result)).toBeVisible();
    expect(compact.getByText("Ran at")).toBeVisible();
    const time = getRunTime(compact);
    expect(time.tagName).toBe("TIME");
    expect(time).toHaveAttribute("datetime", createdAt.toISOString());

    fireEvent.click(name);
    expect(
      screen.getByRole("button", { name: "Close run details" }),
    ).toBeVisible();
  });

  it("lets a long result shrink inside the 390px row instead of running past it", async () => {
    const longResult = "needs-follow-up-on-the-synthetic-shipping-question";
    const saved = run.result;
    run.result = longResult;
    try {
      mountAt(390);
      const label = await screen.findByText(longResult);
      const chip = label.closest(".MuiChip-root");
      expect(chip).toHaveAttribute("title", longResult);
      expect(declaredAt(chip, "max-width", 390)).toBe("100%");
      expect(declaredAt(chip.parentElement, "min-width", 390)).toBe("0");
      const line = within(chip.parentElement.parentElement);
      expect(line.getByText("Result")).toBeVisible();
      expect(
        declaredAt(chip.parentElement.parentElement, "flex-wrap", 390),
      ).toBe("wrap");
    } finally {
      run.result = saved;
    }
  });

  it("keeps the full grid and semantic timestamp on desktop", async () => {
    mountAt(1440);
    const grid = within(screen.getByRole("grid"));
    expect(grid.getByRole("columnheader", { name: "Input" })).toBeVisible();
    expect(grid.getByRole("columnheader", { name: "Reason" })).toBeVisible();
    expect(grid.getByRole("columnheader", { name: "Ran at" })).toBeVisible();
    const time = getRunTime(grid);
    expect(time.tagName).toBe("TIME");
    expect(time).toHaveAttribute("datetime", createdAt.toISOString());
  });

  it("exposes Ran at as a timestamp in the open run details", async () => {
    mountAt(1440);
    fireEvent.click(await screen.findByText(run.eval_name));

    const view = screen.getByRole("group", { name: "Run detail view" });
    const panel = within(view.parentElement.parentElement);
    const row = within(panel.getByText("Ran at").parentElement);
    const expected = "Nov 28, 2026 08:23:09 UTC";
    const time = row.getByText(expected);
    expect(time.tagName).toBe("TIME");
    expect(time).toHaveAttribute("datetime", "2026-11-28T08:23:09.000Z");
    expect(time.textContent).toBe(expected);
  });

  it("lists a Fail verdict as completed when the run itself finished", async () => {
    mountAt(1440);
    expect(await screen.findByText(run.result)).toBeVisible();
    expect(screen.getByText("0.00")).toBeVisible();
    expect(screen.getByText("Completed evaluation runs")).toBeVisible();
    expect(screen.getByText("Completed runs:")).toBeVisible();
    expect(
      screen.queryByText(/successful (evaluation )?runs/i),
    ).not.toBeInTheDocument();
  });

  it("wraps whole date presets at 390px without wrapping the desktop strip", () => {
    mountAt(390);
    const yesterday = screen.getByRole("button", { name: "Yesterday" });
    const strip = yesterday.parentElement;
    expect(declaredAt(strip, "flex-wrap", 390)).toBe("wrap");
    expect(declaredAt(strip, "min-width", 390)).toBe("0");
    expect(declaredAt(strip, "height", 390)).toBe("auto");
    expect(declaredAt(yesterday, "flex-shrink", 390)).toBe("0");
    expect(declaredAt(strip, "flex-wrap", 1440)).not.toBe("wrap");
    expect(declaredAt(strip, "height", 1440)).toBe("28px");
  });
});
