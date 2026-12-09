/* eslint-disable react/prop-types */
import React, { forwardRef } from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import LeaderboardGrid from "../LeaderboardGrid";
import { columnCatalog } from "../leaderboardColumns";

// Render the actual group renderer for each headline column, without AG
// Grid's virtualized DOM (which has no viewport in jsdom).
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(
    { columnDefs, rowData, context },
    _ref,
  ) {
    const node = {
      group: true,
      allLeafChildren: rowData.map((data) => ({ data })),
    };
    return columnDefs
      .filter((col) => col.cellRenderer)
      .map(({ colId, cellRenderer: Cell }) => (
        <section key={colId} aria-label={colId}>
          <Cell data={null} node={node} context={context} />
        </section>
      ));
  }),
}));
vi.mock("src/utils/ag-grid-setup", () => ({}));

const run = {
  run_id: "sample-run",
  experiment_id: "sample-experiment",
  label: "#1",
  status: "Completed",
  listed: true,
  trials: 2,
  target_type: "prompt",
  progress: { total: 20, done: 20 },
  metrics: { latency_p50_s: 1.5, cost_usd: 0.34 },
};
const recording = {
  tries: 34,
  tasks: 17,
  time: { ms: 1500 },
  perTask: { usd: 0.02 },
};
const headlineIds = ["success_rate", "cost_per_task", "latency_p50"];

function mount(recorded) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <LeaderboardGrid
        runs={[run]}
        catalog={columnCatalog([], []).filter((col) =>
          headlineIds.includes(col.id),
        )}
        layout={{ columns: [], hiddenIds: [] }}
        group="none"
        onSelectionChange={vi.fn()}
        onOpenRow={vi.fn()}
        context={{
          numbers: {
            byRun: {
              [run.run_id]: { rate: { n: 18, k: 12, rate: 12 / 18 }, recorded },
            },
          },
        }}
      />
    </QueryClientProvider>,
  );
}

async function hoverBest(column) {
  fireEvent.mouseOver(
    within(screen.getByRole("region", { name: column })).getByText("Best"),
  );
  return screen.findByRole("tooltip");
}

afterEach(cleanup);

describe("Best value measurement sample", () => {
  it.each([
    ["18 counted tries", "success_rate"],
    ["34 timed tries", "latency_p50"],
    ["17 recorded rows", "cost_per_task"],
  ])("explains the sample of %s", async (sample, column) => {
    mount(recording);
    const tip = await hoverBest(column);
    expect(tip).toHaveTextContent(sample);
    expect(tip).not.toHaveTextContent("20 rows");
  });

  it("omits the sample when only a summary median was reported", async () => {
    mount(undefined);
    const tip = await hoverBest("latency_p50");
    expect(tip).toHaveTextContent(/Best of 1 run: #1/);
    expect(tip).not.toHaveTextContent(/, over /);
  });
});
