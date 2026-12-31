// Why an evaluator gave its verdict: in the row panel, in the grid's cells and
// in the downloads, from the answer the server really sends. The text there is
// `explanation` and a try is numbered `trial_number`; the page read `reason`
// and `trial`, so no reason showed anywhere.
/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { useResultRow } from "src/api/develop/run-results";
import {
  fetchResultsExport,
  resultsFile,
  resultsRecords,
} from "src/sections/common/export/resultsExport";
import ScoreCard from "../drawer/ScoreCard";
import ResultsGrid from "../ResultsGrid";

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/Mixpanel", () => ({ trackEvent: vi.fn(), Events: {} }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { name: "Tester" } }),
}));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/EvalHandoffs/OpenInEvalsLink", () => ({
  default: () => null,
}));

const DATASET = "fa20d99c-2c03-493a-b46b-e904de42f120";
const RUN = "061d3901-f278-4763-8199-922b7248e132";
const JUDGE = "a9caf794-4bea-483d-a1b5-848b21bd3a47";
const WORDS = "b1caf794-4bea-483d-a1b5-848b21bd3a48";
const EXAMPLE = "781d923f-c94f-4a34-b43a-986b272e4426";
const OTHER = "881d923f-c94f-4a34-b43a-986b272e4427";
const VERSION = "ba1abac7-808f-499c-aa4f-7b7dd031264a";
const FORMULA = '=HYPERLINK("https://example.invalid")';

// The keys of assessed_scores, trial_record and result_cell (results_grid.py).
const trialScore = (value, explanation, status = "assessed") => ({
  value,
  status,
  passed: value == null ? null : value === 1,
  evaluator_version_id: VERSION,
  explanation,
});
const trial = (number, scores) => ({
  trial_number: number,
  status: "completed",
  output: "echo",
  error: null,
  scores,
  cost_usd: 0.0001,
  wall_ms: 12,
  cost: 0.0001,
  latency_ms: 12,
  trace_id: null,
  result_id: `fc18275e-f701-4219-8249-abcbdaec151${number}`,
  carried: false,
  availability: null,
});
const cellScore = (value, tries, extra = {}) => ({
  value,
  n: value == null ? 0 : tries.length,
  status: value == null ? "not_assessed" : "assessed",
  rule: "assessed_trial_mean",
  total_trials: tries.length,
  error_trials: 0,
  trials: tries,
  ...extra,
});
const serverRow = (id, trials, scores) => ({
  example_id: id,
  row_id: null,
  row_order: 0,
  row_label: "1",
  inputs: { input: "south" },
  expected: { value: null },
  metadata: {},
  results: {
    [RUN]: {
      status: "completed",
      output: "echo",
      scores,
      error: null,
      output_trial_number: 1,
      trials: trials.length,
      trials_detail: trials,
      trace_ids: [null],
      cost_usd: 0.0001,
      cost: 0.0001,
      latency_ms: 12,
      carried: false,
      feedback_row_id: null,
    },
  },
});
const SUMMARY = {
  runs: [{ run_id: RUN, label: "#1", status: "completed" }],
  metrics: [
    { key: JUDGE, name: "Judge", kind: "eval", output_type: "pass_fail" },
    { key: WORDS, name: "Words", kind: "eval", output_type: "pass_fail" },
  ],
};
const answer = (rows) => ({
  data: {
    status: true,
    result: {
      total: rows.length,
      rows,
      summary: SUMMARY,
      pagination: { page: 0, has_more: false },
      scope: { complete: true, selection_id: "s" },
    },
  },
});
const ONE_TRY = serverRow(
  EXAMPLE,
  [
    trial(1, {
      [JUDGE]: trialScore(1, "It names the south."),
      [WORDS]: trialScore(0, null),
    }),
  ],
  {
    [JUDGE]: cellScore(1, [true], { explanation: "It names the south." }),
    [WORDS]: cellScore(0, [false]),
  },
);
const THREE_TRIES = serverRow(
  EXAMPLE,
  [
    trial(1, { [JUDGE]: trialScore(1, FORMULA) }),
    trial(2, { [JUDGE]: trialScore(0, "It names the north.") }),
    trial(3, {
      [JUDGE]: trialScore(null, "Traceback\n  File x.py", "error"),
    }),
  ],
  {
    [JUDGE]: cellScore(0.5, [true, false, null], {
      n: 2,
      error_trials: 1,
      explanation: "It names the north.",
    }),
  },
);

const VIEW = { runIds: [RUN], baselineId: undefined, pills: [], show: "all" };
let client;
const wrap = (node) => (
  <QueryClientProvider client={client}>{node}</QueryClientProvider>
);
function Card({ metric, trialNumber = 1, onTrialChange }) {
  const { data: row } = useResultRow(DATASET, VIEW, EXAMPLE);
  if (!row) return null;
  return (
    <ScoreCard
      def={SUMMARY.metrics.find((m) => m.key === metric)}
      run={{ ...SUMMARY.runs[0], dataset_id: DATASET }}
      result={row.results[RUN]}
      trial={trialNumber}
      onTrialChange={onTrialChange}
      readOnly
    />
  );
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  axios.get.mockReset();
});
afterEach(() => {
  client.clear();
  vi.restoreAllMocks();
});

describe("The row panel", () => {
  it("shows the reason of a score", async () => {
    axios.get.mockResolvedValue(answer([ONE_TRY]));
    render(wrap(<Card metric={JUDGE} />));
    expect(await screen.findByText("It names the south.")).toBeInTheDocument();
    expect(screen.getByText("Reason")).toBeInTheDocument();
  });

  it("says plainly that no reason was saved", async () => {
    axios.get.mockResolvedValue(answer([ONE_TRY]));
    render(wrap(<Card metric={WORDS} />));
    expect(
      await screen.findByText("No reason was saved for this score."),
    ).toBeInTheDocument();
  });

  it("shows each try's own reason and never raw error text", async () => {
    axios.get.mockResolvedValue(answer([THREE_TRIES]));
    const pick = vi.fn();
    const { rerender } = render(
      wrap(<Card metric={JUDGE} trialNumber={2} onTrialChange={pick} />),
    );
    expect(await screen.findByText("Reason · trial 2")).toBeInTheDocument();
    expect(screen.getByText("It names the north.")).toBeInTheDocument();
    expect(screen.queryByText("undefined")).not.toBeInTheDocument();
    fireEvent.click(screen.getByText("1"));
    expect(pick).toHaveBeenCalledWith(1);
    rerender(wrap(<Card metric={JUDGE} trialNumber={3} />));
    await waitFor(() =>
      expect(screen.queryByText("It names the north.")).not.toBeInTheDocument(),
    );
    expect(document.body.innerHTML).not.toContain("Traceback");
  });
});

describe("The downloads", () => {
  const files = async (row) => {
    axios.get.mockResolvedValue(answer([row]));
    const read = await fetchResultsExport(DATASET, VIEW);
    const built = resultsRecords(read);
    const file = (format) =>
      resultsFile({ format, ...built, meta: {}, nameParts: ["results"] }).data;
    return { csv: file("csv"), json: file("json"), jsonl: file("jsonl") };
  };

  it("carry the reason in CSV, JSON and JSONL", async () => {
    const { csv, json, jsonl } = await files(ONE_TRY);
    expect(csv).toContain("#1 Judge reason");
    expect(csv).toContain("It names the south.");
    const evals = JSON.parse(json).rows[0].runs["#1"].evals;
    expect(evals.Judge.reason).toBe("It names the south.");
    expect(evals.Words.reason).toBeNull();
    expect(JSON.parse(jsonl).runs["#1"].evals.Judge.reason).toBe(
      "It names the south.",
    );
  });

  it("neutralize a reason that starts as a formula", async () => {
    const row = structuredClone(ONE_TRY);
    row.results[RUN].scores[JUDGE].explanation = FORMULA;
    const { csv } = await files(row);
    expect(csv).toContain(`"'=HYPERLINK(""https://example.invalid"")"`);
    expect(csv).not.toContain(`"=HYPERLINK`);
  });

  it("name each try and keep raw error text out", async () => {
    const { csv, json } = await files(THREE_TRIES);
    const run = JSON.parse(json).rows[0].runs["#1"];
    expect(run.evals.Judge.reason).toBe(
      `Trial 1: ${FORMULA}\nTrial 2: It names the north.\nTrial 3: The evaluation failed.`,
    );
    expect(run.trials_detail.map((t) => t.trial)).toEqual([1, 2, 3]);
    expect(run.trials_detail[1].evals.Judge.reason).toBe("It names the north.");
    expect(csv).toContain("Trial 2: It names the north.");
    expect(csv + json).not.toContain("Traceback");
  });
});

describe("Eval reasons in cells", () => {
  // A grid page has no reasons unless asked, and no scores per try.
  const plain = (row) => {
    const copy = structuredClone(row);
    const result = copy.results[RUN];
    Object.values(result.scores).forEach((s) => delete s.explanation);
    result.trials_detail = result.trials_detail.map(
      ({ trial_number, status, trace_id }) => ({
        trial_number,
        status,
        trace_id,
      }),
    );
    return copy;
  };
  const rows = [plain(ONE_TRY), { ...plain(ONE_TRY), example_id: OTHER }];
  const grid = (showReasons) =>
    wrap(
      <div style={{ height: 800, width: 900 }}>
        <ResultsGrid
          datasetId={DATASET}
          runIds={[RUN]}
          rows={rows}
          columnDefs={[
            {
              colId: `${JUDGE}|${RUN}`,
              headerName: "Judge",
              width: 300,
              cellRenderer: "scoreCell",
              cellRendererParams: { runId: RUN, metricKey: JUDGE },
            },
          ]}
          context={{
            runsById: { [RUN]: SUMMARY.runs[0] },
            defsByKey: { [JUDGE]: SUMMARY.metrics[0] },
            rowHeight: 104,
            showReasons,
          }}
          rowHeight={104}
        />
      </div>,
    );
  beforeEach(() => {
    // jsdom has no layout; give the grid a size so it draws rows.
    const size = { clientWidth: 900, clientHeight: 800 };
    Object.entries(size).forEach(([name, value]) =>
      vi.spyOn(HTMLElement.prototype, name, "get").mockReturnValue(value),
    );
    vi.spyOn(HTMLElement.prototype, "offsetParent", "get").mockImplementation(
      function () {
        return this.parentElement;
      },
    );
  });

  it("asks for the rows on screen only when it is on", async () => {
    axios.get.mockResolvedValue(
      answer([ONE_TRY, { ...ONE_TRY, example_id: OTHER }]),
    );
    const { rerender } = render(grid(false));
    expect((await screen.findAllByText("Pass")).length).toBe(2);
    expect(axios.get).not.toHaveBeenCalled();

    rerender(grid(true));
    expect((await screen.findAllByText("It names the south.")).length).toBe(2);
    expect(axios.get).toHaveBeenCalledTimes(1);
    const { params } = axios.get.mock.calls[0][1];
    expect(params).toMatchObject({ runs: RUN, reasons: true, page_size: 50 });
    expect(JSON.parse(params.filters)).toEqual([
      { type: "rows", ids: [EXAMPLE, OTHER] },
    ]);
  });

  it("keeps the scores when the reasons cannot be read", async () => {
    axios.get.mockRejectedValue(new Error("offline"));
    render(grid(true));
    await waitFor(() => expect(axios.get).toHaveBeenCalled());
    expect((await screen.findAllByText("Pass")).length).toBe(2);
  });
});
