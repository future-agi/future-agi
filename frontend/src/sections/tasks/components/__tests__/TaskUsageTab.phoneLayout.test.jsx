import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "src/utils/test-utils";
import TaskUsageTab from "../TaskUsageTab";

// On a phone the Usage tab's date-range chips (7D, 30D, 3M, 6M, 12M) ran past
// the right edge in a strip that could not be scrolled, and the runs grid was
// squeezed to about two rows under the chart.

const { mocks, rowCountOf } = vi.hoisted(() => ({
  mocks: { get: vi.fn() },
  rowCountOf: (props) => (Array.isArray(props.data) ? props.data.length : 0),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: {
    project: { getEvalTaskUsage: () => "/tracer/eval-task/get_usage/" },
  },
}));
vi.mock("src/sections/evals/components/UsageChart", () => ({
  default: () => null,
}));
vi.mock("src/components/data-table", () => ({
  DataTable: (props) => (
    <div data-testid="runs-grid" data-rows={rowCountOf(props)} />
  ),
  DataTablePagination: () => null,
}));
vi.mock("../TaskRunTraceDrawer", () => ({ default: () => null }));
vi.mock("@monaco-editor/react", () => ({ default: () => null }));
vi.mock("src/sections/evals/components/DatasetTestMode", () => ({
  JsonValueTree: () => null,
}));
vi.mock("src/sections/develop-detail/DataTab/common", () => ({
  parsePythonReprIfNeeded: (value) => value,
}));

// jsdom has no layout, so these read the style rules rendered for a given
// viewport width: top-level rules always apply, @media rules only when their
// min/max-width matches. Later rules win, as emotion appends in order.
function mediaApplies(mediaText, width) {
  const min = mediaText.match(/min-width:\s*([\d.]+)px/);
  const max = mediaText.match(/max-width:\s*([\d.]+)px/);
  return (!min || width >= Number(min[1])) && (!max || width <= Number(max[1]));
}

function stylesAt(element, width) {
  const out = {};
  const visit = (rules, applies) => {
    Array.from(rules).forEach((rule) => {
      if (rule.media && rule.cssRules) {
        visit(
          rule.cssRules,
          applies && mediaApplies(rule.media.mediaText, width),
        );
        return;
      }
      if (!applies || !rule.selectorText) return;
      let matches = false;
      try {
        matches = element.matches(rule.selectorText);
      } catch {
        matches = false;
      }
      if (!matches) return;
      Array.from(rule.style).forEach((prop) => {
        out[prop] = rule.style.getPropertyValue(prop);
      });
    });
  };
  Array.from(document.styleSheets).forEach((sheet) =>
    visit(sheet.cssRules, true),
  );
  return out;
}

const px = (value) => (value === undefined ? 0 : parseFloat(value));

// flex-shrink and flex-basis from either the longhands or the `flex`
// shorthand.
const flexParts = (styles) => (styles.flex ?? "").trim().split(/\s+/);
const flexShrink = (styles) => {
  if (styles["flex-shrink"] !== undefined) return styles["flex-shrink"];
  const parts = flexParts(styles);
  if (parts.length > 1 && /^[\d.]+$/.test(parts[1])) return parts[1];
  return "1";
};
const flexBasis = (styles) =>
  styles["flex-basis"] ?? flexParts(styles)[2] ?? "0%";

const runs = Array.from({ length: 18 }, (_, i) => ({
  id: `run-${i + 1}`,
  status: "success",
  created_at: "2026-11-27T04:54:00Z",
}));

describe("TaskUsageTab at phone width", () => {
  let queryClient;

  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockResolvedValue({
      data: {
        result: {
          stats: { runs_period: runs.length },
          chart: [{ timestamp: "2026-11-27T00:00:00Z", calls: runs.length }],
          evals: [],
          logs: { results: runs, count: runs.length, has_more: false },
        },
      },
    });
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: Infinity } },
    });
  });

  afterEach(() => queryClient.clear());

  const renderTab = async () => {
    render(
      <QueryClientProvider client={queryClient}>
        <TaskUsageTab taskId="task-1" />
      </QueryClientProvider>,
    );
    await waitFor(() =>
      expect(screen.getByTestId("runs-grid")).toHaveAttribute(
        "data-rows",
        "18",
      ),
    );
  };

  // The picker's own strip scrolls sideways (overflow-x: auto); what it sits
  // in decides whether that strip is ever narrower than its chips.
  const chipStrip = () => {
    let node = screen.getByRole("button", { name: "12M" }).parentElement;
    while (node && stylesAt(node, 390)["overflow-x"] !== "auto") {
      node = node.parentElement;
    }
    return node;
  };

  it("keeps every date-range chip reachable inside a strip that scrolls sideways", async () => {
    await renderTab();
    const strip = chipStrip();
    expect(strip).not.toBeNull();

    // Each chip is a plain button in the tab order, so focusing one scrolls
    // the strip to it.
    ["Custom", "30 mins", "1 hr", "6 hrs", "Today", "Yesterday"]
      .concat(["7D", "30D", "3M", "6M", "12M"])
      .forEach((name) => {
        const chip = screen.getByRole("button", { name, exact: true });
        expect(strip.contains(chip)).toBe(true);
        expect(chip).not.toHaveAttribute("tabindex", "-1");
      });

    // The group holding the strip may not grow wider than the line it is on:
    // it is capped at the line's width and allowed to shrink below the chips'
    // total width, so the strip scrolls instead of running past the screen.
    const group = strip.parentElement;
    const phone = stylesAt(group, 390);
    expect(phone["max-width"]).toBe("100%");
    expect(px(phone["min-width"])).toBe(0);
    // The picker and the evaluation filter take separate lines when needed.
    expect(phone["flex-wrap"]).toBe("wrap");
  });

  it("scrolls a chip reached with Tab fully into the strip", async () => {
    await renderTab();
    const scrollIntoView = vi.fn();
    const chip = screen.getByRole("button", { name: "12M" });
    chip.scrollIntoView = scrollIntoView;
    act(() => chip.focus());
    expect(chip).toHaveFocus();
    expect(scrollIntoView).toHaveBeenCalledWith(
      expect.objectContaining({ inline: "nearest" }),
    );
  });

  it("gives the runs grid room for several rows and lets the tab scroll down to it", async () => {
    await renderTab();
    const gridBox = screen.getByTestId("runs-grid").parentElement;
    const runsSection = gridBox.parentElement;
    const content = runsSection.parentElement;

    const phone = {
      grid: stylesAt(gridBox, 390),
      section: stylesAt(runsSection, 390),
      content: stylesAt(content, 390),
    };
    // A header row plus at least six 36 px rows, as both its floor and its
    // starting height: a zero flex basis would let the grid grow to every
    // row and lose its own scroller.
    expect(px(phone.grid["min-height"])).toBeGreaterThanOrEqual(36 * 7);
    expect(flexBasis(phone.grid)).toMatch(/^\d+px$/);
    expect(px(flexBasis(phone.grid))).toBeGreaterThanOrEqual(36 * 7);
    // The runs section keeps that height instead of being squeezed under
    // the chart, and the tab content scrolls vertically to reach it.
    expect(flexShrink(phone.section)).toBe("0");
    expect(phone.content["overflow-y"]).toBe("auto");

    // Wide screens keep the grid filling the space left under the chart.
    const wide = {
      grid: stylesAt(gridBox, 1440),
      section: stylesAt(runsSection, 1440),
      content: stylesAt(content, 1440),
    };
    expect(px(wide.grid["min-height"])).toBe(0);
    expect(flexBasis(wide.grid)).toBe("0%");
    expect(px(wide.section["min-height"])).toBe(0);
    expect(flexShrink(wide.section)).toBe("1");
    expect(wide.content["overflow-y"] ?? "visible").toBe("visible");
  });
});
