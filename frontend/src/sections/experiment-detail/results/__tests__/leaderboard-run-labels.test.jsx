/* eslint-disable react/prop-types */
// One leaderboard run's results (Open full results) name the run as the
// board does (#2 in the heading). The run's own index (#3) and upload name
// would read as a second rank, so the grid headers and the drawer's output
// card say "This run" where a run chip stands elsewhere.
// Every other results view keeps its run chips.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/Mixpanel", () => ({ trackEvent: vi.fn(), Events: {} }));
vi.mock("src/sections/common/ValueViewer/ValueViewer", () => ({
  default: ({ value }) => <div>{String(value ?? "")}</div>,
}));
vi.mock(
  "src/sections/experiment-detail/results/drawer/ProductionRetestCard",
  async (original) => ({ ...(await original()), default: () => null }),
);
vi.mock("src/sections/common/BestOf/BestOfCard", async (original) => ({
  ...(await original()),
  default: () => null,
}));
vi.mock(
  "src/sections/annotations/queues/components/add-to-queue-dialog",
  async (original) => ({ ...(await original()), default: () => null }),
);
vi.mock("src/sections/common/Lenses/ModalityLens", async (original) => ({
  ...(await original()),
  default: () => null,
}));
vi.mock(
  "src/sections/experiment-detail/results/drawer/ScoreCard",
  async (original) => ({ ...(await original()), default: () => null }),
);
vi.mock(
  "src/sections/experiment-detail/results/AddResultsToDatasetDialog",
  async (original) => ({ ...(await original()), default: () => null }),
);
vi.mock(
  "src/sections/develop-detail/Review/CorrectedOutputsBlock",
  async (original) => ({ ...(await original()), default: () => null }),
);
vi.mock(
  "src/sections/develop-detail/Review/PairVoteStrip",
  async (original) => ({ ...(await original()), default: () => null }),
);
vi.mock("src/api/develop/run-results", async (original) => ({
  ...(await original()),
  useRerunResultCells: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock(
  "src/sections/experiment-detail/results/drawer/ScoreMatrix",
  async (original) => ({
    ...(await original()),
    default: () => null,
    hasTrialGlyphs: () => false,
  }),
);
vi.mock(
  "src/sections/experiment-detail/results/drawer/usePairVote",
  async (original) => ({ ...(await original()), usePairVote: () => ({}) }),
);
vi.mock("src/sections/common/Runs/RunChip", async (original) => ({
  ...(await original()),
  default: ({ run }) => <span>{`${run.label} ${run.name}`}</span>,
}));
vi.mock(
  "src/sections/experiment-detail/results/RunSourceBlock",
  async (original) => ({
    ...(await original()),
    useRunWithConfig: (run) => ({ full: run }),
  }),
);

import { buildResultColumns, OUTPUT_KEY } from "../resultsColumns";
import { ResultRunColumnHeader } from "../../ExperimentData/CustomExperimentColumnHeader";
import ResultCompareTab from "../drawer/ResultCompareTab";

const RUN = {
  run_id: "r3",
  label: "#3",
  name: "Upload",
  status: "Completed",
  config: { kind: "upload" },
};
const METRIC = { key: "acc", kind: "eval", output_type: "pass_fail" };
const SUMMARY = { runs: [{ run_id: "r3" }], metrics: [METRIC] };

const columns = (boardRun) =>
  buildResultColumns({
    summary: SUMMARY,
    runsById: { r3: RUN },
    boardRun,
  });
const group = (cols, id) => cols.find((c) => c.groupId === id);

afterEach(cleanup);

describe("the run's columns in one leaderboard run's results", () => {
  it("heads the output column as this run", () => {
    const [child] = group(columns(true), OUTPUT_KEY).children;
    expect(child.headerName).toBe("This run");
    expect(child.headerComponentParams.boardEntry).toBe(true);
  });

  it("names a score column by its evaluation, without the run chip", () => {
    const [child] = group(columns(true), "acc").children;
    expect(child.headerName).not.toContain("#3");
    expect(child.headerComponentParams.run).toBeUndefined();
  });

  it("keeps the run chips of every other results view", () => {
    const cols = columns(false);
    const [out] = group(cols, OUTPUT_KEY).children;
    expect(out.headerName).toBe("#3");
    expect(out.headerComponentParams.boardEntry).toBeFalsy();
    const [score] = group(cols, "acc").children;
    expect(score.headerComponentParams.run).toBe(RUN);
  });

  it("shows this run in the output header", () => {
    render(<ResultRunColumnHeader run={RUN} boardEntry />);
    expect(screen.getByText("This run")).toBeInTheDocument();
    expect(screen.queryByText("#3 Upload")).toBeNull();
  });

  it("keeps the run chip in an output header elsewhere", () => {
    render(<ResultRunColumnHeader run={RUN} />);
    expect(screen.getByText("#3 Upload")).toBeInTheDocument();
    expect(screen.queryByText("This run")).toBeNull();
  });
});

const ROW = {
  example_id: "e1",
  row_order: 0,
  inputs: { question: "Name a colour" },
  results: {
    r3: {
      status: "completed",
      output: "Blue",
      trials_detail: [{ trial_number: 1, status: "completed", output: "Blue" }],
    },
  },
};

function renderDrawer(rowsFromOne) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, enabled: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ResultCompareTab
        datasetId="d1"
        row={ROW}
        runs={[RUN]}
        baselineId="r3"
        focusedRunId="r3"
        trial={1}
        summary={{ metrics: [METRIC] }}
        onTrialChange={() => {}}
        onOpenTab={() => {}}
        readOnly
        rowsFromOne={rowsFromOne}
      />
    </QueryClientProvider>,
  );
}

describe("the drawer's output card in one leaderboard run's results", () => {
  it("names the output as this run", () => {
    renderDrawer(true);
    expect(screen.getByText("This run")).toBeInTheDocument();
    expect(screen.queryByText("#3 Upload")).toBeNull();
  });

  it("keeps the run chip in every other drawer", () => {
    renderDrawer(false);
    expect(screen.getByText("#3 Upload")).toBeInTheDocument();
    expect(screen.queryByText("This run")).toBeNull();
  });
});
