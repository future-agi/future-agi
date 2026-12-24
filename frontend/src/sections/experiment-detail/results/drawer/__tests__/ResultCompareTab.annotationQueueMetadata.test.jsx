/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";

const capturedDialogProps = vi.hoisted(() => ({ current: null }));
const requests = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: requests,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/Mixpanel", () => ({ trackEvent: vi.fn(), Events: {} }));
vi.mock("src/sections/common/ValueViewer/ValueViewer", () => ({
  default: ({ value }) => (
    <div>{typeof value === "string" ? value : JSON.stringify(value)}</div>
  ),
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
  () => ({
    default: (props) => {
      capturedDialogProps.current = props;
      return <div data-testid="mock-add-to-queue-dialog" />;
    },
  }),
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
  default: ({ run }) => <span>{run.label}</span>,
}));
vi.mock(
  "src/sections/experiment-detail/results/RunSourceBlock",
  async (original) => ({
    ...(await original()),
    useRunWithConfig: (run) => ({ full: run }),
  }),
);

import ResultCompareTab from "../ResultCompareTab";

const DATASET_ID = "8b1c0f6e-0000-4000-8000-00000000d5e8";
const ROW_ID = "11111111-1111-4111-8111-111111111111";
const EXAMPLE_ID = "22222222-2222-4222-8222-222222222222";
const RUN_A = {
  run_id: "run-a",
  experiment_id: "exp-a",
  label: "#1A",
  name: "Baseline run",
};
const RUN_B = {
  run_id: "run-b",
  experiment_id: "exp-b",
  label: "#2B",
  name: "Focused run",
};

const ROW = {
  example_id: EXAMPLE_ID,
  row_id: ROW_ID,
  legacy_row_id: ROW_ID,
  row_order: 0,
  row_label: "Repeat GREEN",
  inputs: { prompt: "Repeat GREEN" },
  expected: { value: "GREEN" },
  results: {
    "run-a": {
      status: "completed",
      output: "RED",
      scores: { exact_match: { value: 0, status: "failed" } },
      trials_detail: [{ trial_number: 1, status: "completed", output: "RED" }],
    },
    "run-b": {
      status: "completed",
      output: "GREEN",
      scores: { exact_match: { value: 1, status: "passed" } },
      trials_detail: [
        { trial_number: 1, status: "completed", output: "GREEN" },
      ],
    },
  },
};

function renderCompareTab({ focusedRunId = "run-b" } = {}) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <ResultCompareTab
        datasetId={DATASET_ID}
        row={ROW}
        runs={[RUN_A, RUN_B]}
        baselineId="run-a"
        focusedRunId={focusedRunId}
        metrics={[
          { key: "exact_match", kind: "eval", output_type: "pass_fail" },
        ]}
        summary={{
          dataset: { id: DATASET_ID, name: "lantern-check" },
          metrics: [
            { key: "exact_match", kind: "eval", output_type: "pass_fail" },
          ],
        }}
        colors={{
          "run-a": { accent: "#2563eb" },
          "run-b": { accent: "#16a34a" },
        }}
        diff="off"
        onDiffChange={vi.fn()}
        onTrialChange={vi.fn()}
        onOpenTab={vi.fn()}
      />
    </QueryClientProvider>,
  );
}

describe("ResultCompareTab add to annotation queue itemMetadata", () => {
  beforeEach(() => {
    capturedDialogProps.current = null;
    requests.get.mockResolvedValue({ data: { result: [] } });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("passes row_id and focused run itemMetadata (input, output, scores) to AddToQueueDialog", () => {
    renderCompareTab({ focusedRunId: "run-b" });

    fireEvent.click(
      screen.getByRole("button", { name: /add to annotation queue/i }),
    );

    expect(screen.getByTestId("mock-add-to-queue-dialog")).toBeInTheDocument();
    expect(capturedDialogProps.current).toMatchObject({
      sourceType: "dataset_row",
      sourceIds: [ROW_ID],
      itemMetadata: {
        example_id: EXAMPLE_ID,
        run_id: "run-b",
        experiment_id: "exp-b",
        input: { prompt: "Repeat GREEN" },
        output: "GREEN",
        scores: { exact_match: { value: 1, status: "passed" } },
      },
    });
  });

  it("'Edit in dataset' opens the dataset's own row, not the example id", () => {
    renderCompareTab();
    fireEvent.click(screen.getByRole("button", { name: "Edit in dataset" }));
    const params = new URLSearchParams(window.location.search);
    expect(params.get("row")).toBe(ROW_ID);
    expect(params.get("edit")).toBe("expected");
    window.history.replaceState(null, "", "/");
  });

  it("falls back to the first run when focusedRunId is null", () => {
    renderCompareTab({ focusedRunId: null });

    fireEvent.click(
      screen.getByRole("button", { name: /add to annotation queue/i }),
    );

    expect(capturedDialogProps.current).toMatchObject({
      sourceType: "dataset_row",
      sourceIds: [ROW_ID],
      itemMetadata: {
        example_id: EXAMPLE_ID,
        run_id: "run-a",
        experiment_id: "exp-a",
        input: { prompt: "Repeat GREEN" },
        output: "RED",
        scores: { exact_match: { value: 0, status: "failed" } },
      },
    });
  });
});
