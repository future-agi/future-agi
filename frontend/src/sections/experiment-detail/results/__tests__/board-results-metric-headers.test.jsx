import React from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import LeaderboardRunDrawer from "src/sections/common/Leaderboards/LeaderboardRunDrawer";
import { resolveColumns } from "src/sections/common/ux/oneview/columnLayout";
import ResultGroupHeader from "../headers/ResultGroupHeader";
import ResultMetricHeader from "../headers/ResultMetricHeader";
import {
  buildResultColumns,
  resultsColumnCatalog,
  scorePinFor,
} from "../resultsColumns";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));

afterEach(cleanup);

const primary = {
  key: "eval:correctness",
  name: "answer_correctness",
  output_type: "pass_fail",
  higher_is_better: true,
  version: "v1",
};
const latency = {
  key: "eval:latency",
  name: "latency_ms",
  output_type: "score",
  higher_is_better: false,
  version: "v1",
};
const helpfulness = {
  key: "eval:helpfulness",
  name: "Helpfulness",
  output_type: "score",
  higher_is_better: true,
  pass_threshold: 0.5,
  version: "v1",
};
const run = {
  run_id: "r2",
  dataset_id: "d1",
  name: "claude · detailed",
  rank: 2,
};
const board = {
  columns: [primary, latency, helpfulness],
  rows: [{ ...run, values: { [latency.key]: 1193 } }],
  unranked: [],
};
const summary = {
  runs: [run],
  metrics: [primary, latency, helpfulness],
  aggregates: {
    [latency.key]: {
      r2: {
        // The board mean and the mean of the currently filtered rows differ.
        value: 985,
        rule: "assessed_example_mean",
        median: 914,
        run_reducer: "max",
        reducers: { max: { value: null } },
      },
    },
  },
};
const width = 1440 - 200 - 24 - 2 - 16; // Rail, page padding, border, scrollbar.
const pin = { primaryKey: primary.key, gridWidth: width };
const catalog = resultsColumnCatalog(summary, {
  ...pin,
  scorePin: scorePinFor(summary, pin),
});
const columns = (options = {}) =>
  buildResultColumns({
    summary,
    boardRun: true,
    board,
    agg: "run",
    layout: resolveColumns(catalog, {}),
    handlers: { groupMenu: () => [{ label: "Sort by score" }] },
    ...options,
  });
const groupFor = (metric, options) =>
  columns(options).find((col) => col.groupId === metric.key);
const renderGroup = (metric) => {
  const group = groupFor(metric);
  const { container } = render(
    <ResultGroupHeader group={group.headerGroupComponentParams.resultGroup} />,
  );
  return { group, container };
};
const metricHeader = (options) => (
  <ResultMetricHeader
    {...groupFor(latency, options).children[0].headerComponentParams}
    context={{ rowsFromOne: true }}
  />
);

it("wraps the full pinned Answer correctness title and grows its header row", () => {
  const { group } = renderGroup(primary);
  expect(group.children[0].pinned).toBe("left");
  const style = getComputedStyle(screen.getByText("Answer correctness"));
  expect(style.whiteSpace).toBe("normal");
  expect(style.webkitLineClamp).toBe("");
  expect(group.autoHeaderHeight).toBe(true);
});

it("keeps the trailing Helpfulness heading and controls within the grid", () => {
  const { group } = renderGroup(helpfulness);
  const cols = columns();
  expect(cols.at(-1).groupId).toBe(helpfulness.key);
  const widthWithSelection = cols
    .flatMap((col) => col.children ?? [col])
    .reduce((sum, col) => sum + (col.flex ? col.minWidth : col.width), 44);
  expect(widthWithSelection).toBeLessThanOrEqual(width);
  expect(
    getComputedStyle(screen.getByText("Helpfulness").parentElement).flexWrap,
  ).toBe("wrap");
  expect(group.autoHeaderHeight).toBe(true);
});

it("shows the same named run mean as the leaderboard drawer", () => {
  const { container } = render(
    <>
      <LeaderboardRunDrawer
        board={board}
        run={board.rows[0]}
        onClose={() => {}}
      />
      {metricHeader()}
    </>,
  );
  const drawer = screen.getByTestId("leaderboard-run-drawer");
  const drawerLatency = within(drawer).getAllByText("1.19 s")[0];
  expect(
    within(container).queryByText(drawerLatency.textContent),
  ).toBeInTheDocument();
  expect(within(container).getByText("Run mean")).toBeInTheDocument();
  // The run's own rule ("max") did not make this number, so it is not named.
  expect(within(container).queryByText("Best")).toBeNull();
});

it("uses the results mean when the board is unavailable and the run reducer is empty", () => {
  render(metricHeader({ board: null }));
  expect(screen.queryByText("0.98 s")).toBeInTheDocument();
  expect(screen.getByText("Mean")).toBeInTheDocument();
});

it("names the median when the user explicitly switches the aggregate", () => {
  render(metricHeader({ agg: "median" }));
  expect(screen.getByText("0.91 s")).toBeInTheDocument();
  expect(screen.queryByText("Median")).toBeInTheDocument();
});

it("shows the mean of the results selection when the user chooses Average", () => {
  render(metricHeader({ agg: "avg" }));
  expect(screen.getByText("0.98 s")).toBeInTheDocument();
  expect(screen.queryByText("Mean")).toBeInTheDocument();
});

it.each([
  [
    "Latency",
    latency,
    "Evaluator version v1",
    "Version of the evaluator used for this run.",
  ],
  [
    "Helpfulness",
    helpfulness,
    "Helpfulness score shading",
    "Yellow marks scores from 0.60 to below 0.80.",
  ],
])(
  "explains the %s header detail from the keyboard",
  async (_title, metric, name, help) => {
    renderGroup(metric);
    const trigger = screen.queryByRole("button", { name });
    expect(trigger).toBeInTheDocument();
    const user = userEvent.setup();
    // Shading comes after the version tag, so it takes one extra tab.
    await user.tab();
    if (metric === helpfulness) await user.tab();
    expect(trigger).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(help);
  },
);

it("lets Tab move through the group controls and then across columns", () => {
  const { group, container } = renderGroup(helpfulness);
  const suppress = group.suppressHeaderKeyboardEvent;
  expect(suppress).toBeTypeOf("function");
  // The outer focus target is supplied by AG Grid, not the header renderer.
  container.classList.add("ag-header-group-cell");
  const [version, shading, menu] = within(container).getAllByRole("button");
  const tab = (target, shiftKey = false) =>
    suppress({ event: { key: "Tab", shiftKey, target } });
  expect(tab(container)).toBe(true);
  expect(tab(version)).toBe(true);
  expect(tab(shading)).toBe(true);
  expect(tab(menu)).toBe(false);
  expect(tab(shading, true)).toBe(true);
  expect(tab(version, true)).toBe(false);
});

it("explains the yellow band on hover without calling it a pass or fail", async () => {
  renderGroup(helpfulness);
  const trigger = screen.queryByRole("button", {
    name: "Helpfulness score shading",
  });
  expect(trigger).toBeInTheDocument();
  fireEvent.mouseOver(trigger);
  expect(await screen.findByRole("tooltip")).toHaveTextContent(
    "Shading does not mark a pass or fail.",
  );
});

it("opens the evaluator version explanation with a tap and dismisses it with Escape", async () => {
  renderGroup(latency);
  const trigger = screen.queryByRole("button", {
    name: "Evaluator version v1",
  });
  expect(trigger).toBeInTheDocument();
  fireEvent.touchStart(trigger);
  fireEvent.touchEnd(trigger);
  // A tap emits a click, without having to hold for the tooltip delay.
  fireEvent.click(trigger);
  expect(await screen.findByRole("tooltip")).toHaveTextContent(
    "Version of the evaluator used for this run.",
  );
  fireEvent.keyDown(trigger, { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
});
