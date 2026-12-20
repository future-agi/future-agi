/* eslint-disable react/prop-types */
// One leaderboard run's results (Open full results) read every time in one
// unit: seconds with two decimals (`0.64 s`, `1.80 s`), never `640 ms` next
// to `1.8 s`. The grid's Wall time and latency evals, the header's value
// and the drawer's latency values all read so; every other results view
// keeps its ordinary formatting.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import { OpsCell, ScoreCellRenderer } from "../results/cells/MetricCells";
import ResultMetricHeader from "../results/headers/ResultMetricHeader";
import OutputCard from "../results/drawer/OutputCard";
import ResultCompareTab from "../results/drawer/ResultCompareTab";
import { costLine, transcriptLine } from "../results/drawer/artifactsModel";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Runs/RunChip", async (original) => ({
  ...(await original()),
  default: ({ run }) => <span>{run?.label}</span>,
}));
vi.mock("src/sections/common/ValueViewer/ValueViewer", () => ({
  default: ({ value }) => <div>{String(value)}</div>,
}));
vi.mock(
  "src/sections/experiment-detail/results/drawer/CellHistory",
  async (original) => ({ ...(await original()), default: () => null }),
);
vi.mock(
  "src/sections/experiment-detail/results/RunSourceBlock",
  async (original) => ({
    ...(await original()),
    useRunWithConfig: (run) => ({ full: run }),
  }),
);

afterEach(cleanup);

const RUN = "run-1";
const run = { run_id: RUN, label: "claude-sonnet", status: "Completed" };
const WALL = {
  key: "ops:latency",
  name: "Latency",
  kind: "system",
  output_type: "ms",
  higher_is_better: false,
};
const LATENCY_EVAL = {
  key: "metric-latency",
  name: "latency_ms",
  kind: "eval",
  output_type: "score",
  higher_is_better: false,
};

const opsRow = (ms) => ({
  example_id: "e1",
  results: { [RUN]: { status: "completed", latency_ms: ms } },
});
const ctx = (extra = {}) => ({
  defsByKey: { [WALL.key]: WALL, [LATENCY_EVAL.key]: LATENCY_EVAL },
  runsById: { [RUN]: run },
  ...extra,
});

describe("times on one leaderboard run's results", () => {
  it("reads Wall time cells in seconds below and above one second", () => {
    render(
      <>
        <OpsCell
          data={opsRow(640)}
          context={ctx({ rowsFromOne: true })}
          runId={RUN}
          metricKey="ops:latency"
        />
        <OpsCell
          data={opsRow(1800)}
          context={ctx({ rowsFromOne: true })}
          runId={RUN}
          metricKey="ops:latency"
        />
      </>,
    );
    expect(screen.getByText("0.64 s")).toBeInTheDocument();
    expect(screen.getByText("1.80 s")).toBeInTheDocument();
    expect(screen.queryByText("640 ms")).toBeNull();
  });

  it("reads a latency eval cell in seconds", () => {
    render(
      <ScoreCellRenderer
        data={{
          example_id: "e1",
          expected: { value: null },
          results: {
            [RUN]: {
              status: "completed",
              scores: {
                [LATENCY_EVAL.key]: { value: 640, n: 1, status: "assessed" },
              },
            },
          },
        }}
        context={ctx({ rowsFromOne: true })}
        runId={RUN}
        metricKey={LATENCY_EVAL.key}
      />,
    );
    expect(screen.getByText("0.64 s")).toBeInTheDocument();
  });

  it("names the Wall time statistic and displays the value in seconds", () => {
    render(
      <ResultMetricHeader
        def={WALL}
        run={run}
        aggregate={{ value: 640, agg: "p50" }}
        isBaseline={false}
        context={{ rowsFromOne: true }}
      />,
    );
    expect(screen.getByText("0.64 s")).toBeInTheDocument();
    expect(screen.getByText("Median")).toBeInTheDocument();
  });

  it("reads the drawer's latency in seconds", () => {
    render(
      <OutputCard
        run={run}
        result={{
          status: "completed",
          output: "Paris",
          trials_detail: [{ trial: 1, output: "Paris", latency_ms: 640 }],
        }}
        trial={1}
        isBaseline
        seconds
      />,
    );
    expect(screen.getByText("0.64 s")).toBeInTheDocument();
  });

  it.each([
    { rowsFromOne: true, label: "This run", value: "0.64 s" },
    { rowsFromOne: false, label: run.label, value: "640.00" },
  ])(
    "shows $value in the drawer's Scores for $label",
    ({ rowsFromOne, label, value }) => {
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false, enabled: false } },
      });
      render(
        <QueryClientProvider client={client}>
          <ResultCompareTab
            datasetId="d1"
            row={{
              example_id: "e1",
              results: {
                [RUN]: {
                  status: "completed",
                  output: "Paris",
                  scores: {
                    [LATENCY_EVAL.key]: {
                      value: 640,
                      n: 1,
                      status: "assessed",
                    },
                  },
                },
              },
            }}
            runs={[run]}
            baselineId={RUN}
            focusedRunId={RUN}
            trial={1}
            summary={{ metrics: [LATENCY_EVAL] }}
            diff="off"
            rowsFromOne={rowsFromOne}
            readOnly
          />
        </QueryClientProvider>,
      );
      const cell = screen.getByRole("button", {
        name: `${LATENCY_EVAL.name} ${label}`,
      });
      expect(within(cell).getByText(value)).toBeInTheDocument();
    },
  );

  it("reads the artifacts' wall time in seconds", () => {
    const cost = {
      total_usd: 0.21,
      model_calls: 9,
      tokens_in: 4,
      tokens_out: 2,
    };
    expect(costLine(cost, 640, { seconds: true })).toContain("wall 0.64 s");
    expect(
      transcriptLine({ turns: 2, tool_calls: 1 }, 74200, [], { seconds: true }),
    ).toContain("74.20 s");
  });

  it("keeps ms and s on every other results view", () => {
    render(
      <>
        <OpsCell
          data={opsRow(640)}
          context={ctx()}
          runId={RUN}
          metricKey="ops:latency"
        />
        <ResultMetricHeader
          def={WALL}
          run={run}
          aggregate={{ value: 1800, agg: "p50" }}
          isBaseline={false}
          context={{}}
        />
      </>,
    );
    expect(screen.getByText("640 ms")).toBeInTheDocument();
    expect(screen.getByText("1.8 s")).toBeInTheDocument();
    expect(screen.queryByText("Median")).toBeNull();
  });
});
