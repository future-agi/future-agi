// While the leaderboard's numbers are still being read, the number cells show
// a skeleton, never an em dash. Once the read answers (or fails) the cells
// say what they know.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import useLeaderboardNumbers from "../useLeaderboardNumbers";
import { withGroupBest, withNumbersLoading } from "../numbersLoading";
import { UpdatedCell } from "../R4Cells";
import { LeaderboardContext } from "../cellContext";

vi.mock("src/sections/common/Datasets/datasetKind", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetKind: () => ({ kind: "default" }),
}));

const run = {
  run_id: "r1",
  label: "#1A",
  status: "Completed",
  listed: true,
  comparison_group: "plan",
  dataset_version: { id: "v", number: 1 },
  trials: 1,
  progress: { done: 1, total: 1 },
};
const view = { datasetId: "ds", allRuns: [run], baselineRun: run };

const matrix = () => ({
  data: {
    status: true,
    result: {
      rows: [
        {
          row_id: "row-1",
          label: "Row 1",
          values: {},
          source: null,
          cells: {
            r1: {
              trials: [true],
              trial_numbers: [1],
              cost_usd: [0.01],
              wall_ms: [1000],
              trace_summary: [{ status: "completed" }],
            },
          },
        },
      ],
      columns: {
        r1: {
          trials: 1,
          status: "completed",
          trial_count_source: "immutable_plan",
          pass_fail_evals: 1,
        },
      },
      total: 1,
      scope: { complete: true, selection_id: "s" },
      pagination: { page: 0, page_size: 500, has_more: false, next: null },
    },
  },
});

let client;
let latest;
function Probe() {
  latest = useLeaderboardNumbers(view);
  return null;
}
const mount = () =>
  render(
    <QueryClientProvider client={client}>
      <Probe />
    </QueryClientProvider>,
  );

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  latest = null;
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.restoreAllMocks();
});

describe("leaderboard numbers loading flag", () => {
  it("is true while the first matrix read is out, false once it answers", async () => {
    let answer;
    vi.spyOn(axios, "get").mockImplementation(
      () => new Promise((resolve) => (answer = resolve)),
    );
    mount();
    await waitFor(() => expect(latest).not.toBeNull());
    expect(latest.loading).toBe(true);
    await act(async () => answer(matrix()));
    await waitFor(() => expect(latest.loading).toBe(false));
    expect(latest.matrix).not.toBeNull();
  });

  it("is false after the read fails, so the cells can say so", async () => {
    vi.spyOn(axios, "get").mockRejectedValue(new Error("Unavailable"));
    mount();
    await waitFor(() => expect(latest.matrixError).toBe(true));
    expect(latest.loading).toBe(false);
  });

  it("is false when there is nothing to read", async () => {
    vi.spyOn(axios, "get").mockResolvedValue(matrix());
    const none = { datasetId: "ds", allRuns: [], baselineRun: null };
    function Empty() {
      latest = useLeaderboardNumbers(none);
      return null;
    }
    render(
      <QueryClientProvider client={client}>
        <Empty />
      </QueryClientProvider>,
    );
    expect(latest.loading).toBe(false);
  });
});

describe("number cells while loading", () => {
  const Cell = () => <span>71.4%</span>;
  const Wrapped = withNumbersLoading(Cell);
  const ctx = (loading) => ({ numbers: { loading } });

  it("shows a skeleton and no dash or number while the numbers load", () => {
    render(<Wrapped context={ctx(true)} data={run} node={{}} />);
    expect(screen.getByTestId("lb-cell-loading")).toBeInTheDocument();
    expect(screen.queryByText("71.4%")).toBeNull();
    expect(screen.queryByText("—")).toBeNull();
  });

  it("renders the cell once the numbers have loaded", () => {
    render(<Wrapped context={ctx(false)} data={run} node={{}} />);
    expect(screen.getByText("71.4%")).toBeInTheDocument();
    expect(screen.queryByTestId("lb-cell-loading")).toBeNull();
  });

  it("shows a skeleton on a group row too, not its dash", () => {
    render(<Wrapped context={ctx(true)} data={null} node={{ group: true }} />);
    expect(screen.getByTestId("lb-cell-loading")).toBeInTheDocument();
    expect(screen.queryByText("71.4%")).toBeNull();
  });

  it("leaves a group row to its own renderer once loaded", () => {
    render(<Wrapped context={ctx(false)} data={null} node={{ group: true }} />);
    expect(screen.getByText("71.4%")).toBeInTheDocument();
  });
});

describe("Updated column while the numbers load", () => {
  it("shows a skeleton, not a time, until the numbers arrive", () => {
    const Cell = withNumbersLoading(UpdatedCell);
    render(
      <Cell
        context={{ numbers: { loading: true } }}
        data={{ ...run, completed_at: "2026-11-24T10:00:00Z" }}
        node={{}}
      />,
    );
    expect(screen.getByTestId("lb-cell-loading")).toBeInTheDocument();
    expect(screen.queryByText(/ago|just now/)).toBeNull();
  });
});

describe("group row aggregates", () => {
  const Cell = () => <span>95.0%</span>;
  const best = (extra = {}) =>
    withGroupBest(Cell, {
      valueOf: (r) => r.score,
      pick: "max",
      format: (v) => `${v.toFixed(1)}%`,
      ...extra,
    });
  const runs = [
    { ...run, run_id: "a", label: "#1", score: 80, status: "Completed" },
    { ...run, run_id: "b", label: "#2", score: 95, status: "Completed" },
  ];
  const groupNode = {
    group: true,
    allLeafChildren: runs.map((data) => ({ data })),
  };

  it("labels the group's best and names the run in its tooltip, with no medal", () => {
    const Wrapped = best();
    render(<Wrapped context={{}} data={null} node={groupNode} />);
    expect(screen.getByTestId("group-best-label")).toHaveTextContent("Best");
    expect(screen.getByText("95.0%")).toBeInTheDocument();
    expect(screen.getByTestId("group-best")).toHaveAttribute(
      "aria-label",
      "Best: #2 (95.0%)",
    );
    expect(screen.queryByTestId("run-card-medal")).toBeNull();
    expect(document.querySelector('[data-testid="best-mark"]')).toBeNull();
  });

  it("takes the lowest when lower is better", () => {
    const Wrapped = best({ pick: "min" });
    render(<Wrapped context={{}} data={null} node={groupNode} />);
    expect(screen.getByText("80.0%")).toBeInTheDocument();
  });

  it("stays empty while no run in the group has a value", () => {
    const Wrapped = best({ valueOf: () => null });
    const { container } = render(
      <Wrapped context={{}} data={null} node={groupNode} />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("reads the live context, not the grid's stale one, so numbers that arrive later count", () => {
    const Wrapped = best({
      valueOf: (r, p) => (p.context.ready ? r.score : null),
    });
    render(
      <LeaderboardContext.Provider value={{ ready: true }}>
        <Wrapped context={{ ready: false }} data={null} node={groupNode} />
      </LeaderboardContext.Provider>,
    );
    expect(screen.getByText("95.0%")).toBeInTheDocument();
  });

  it("still shows a run row's own cell", () => {
    const Wrapped = best();
    render(<Wrapped context={{}} data={run} node={{}} />);
    expect(screen.getByText("95.0%")).toBeInTheDocument();
  });
});
