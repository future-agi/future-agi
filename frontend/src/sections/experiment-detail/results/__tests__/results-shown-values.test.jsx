// What the results page and its downloads show for a score, from the answer the
// server really sends (assessed_scores, trial_record, result_cell and
// project_feedback): the file says Passed / Failed or the label picked, not
// 1 / 0; the score card names the evaluator's version, and offers the
// evaluator's trace only for a score that has one.
/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { useResultRow } from "src/api/develop/run-results";
import {
  fetchResultsExport,
  resultsFile,
  resultsMeta,
  resultsRecords,
} from "src/sections/common/export/resultsExport";
import ScoreCard from "../drawer/ScoreCard";
import OutputCell from "../cells/OutputCell";
import { ScoreCellRenderer } from "../cells/MetricCells";
import { expectedPlanOf } from "../addToDatasetModel";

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
  default: ({ traceId }) => <div data-testid="trace-drawer">{traceId}</div>,
}));
vi.mock("src/sections/common/EvalHandoffs/OpenInEvalsLink", () => ({
  default: () => null,
}));

const DATASET = "fa20d99c-2c03-493a-b46b-e904de42f120";
const RUN = "061d3901-f278-4763-8199-922b7248e132";
const EXAMPLE = "781d923f-c94f-4a34-b43a-986b272e4426";
const VERSION = "ba1abac7-808f-499c-aa4f-7b7dd031264a";
const TRACE = "0af76519-16cd-43dd-8448-eb211c80319c";
const JUDGE = "a9caf794-4bea-483d-a1b5-848b21bd3a47";
const GRADE = "b1caf794-4bea-483d-a1b5-848b21bd3a48";
const FLAWS = "c1caf794-4bea-483d-a1b5-848b21bd3a49";
const CLOSE = "d1caf794-4bea-483d-a1b5-848b21bd3a50";

const metric = (key, name, output_type, extra = {}) => ({
  key,
  name,
  kind: "eval",
  output_type,
  higher_is_better: true,
  pass_threshold: null,
  choice_scores: null,
  versions: { [RUN]: VERSION },
  version_labels: { [RUN]: "v2" },
  ...extra,
});
const METRICS = [
  metric(JUDGE, "Judge", "pass_fail"),
  metric(GRADE, "Grade", "choice", {
    choice_scores: { Good: 1, Partial: 0.5, Bad: 0 },
  }),
  // pinned_choice_scores sends no map for an evaluator of several choices.
  metric(FLAWS, "Flaws", "choice"),
  metric(CLOSE, "Closeness", "score"),
];
const SUMMARY = {
  baseline: null,
  runs: [{ run_id: RUN, label: "#1", status: "completed" }],
  metrics: METRICS,
};

const trialScore = (value, extra = {}) => ({
  value,
  status: "assessed",
  passed: null,
  evaluator_version_id: VERSION,
  explanation: null,
  ...extra,
});
const cellScore = (value, n = 1, extra = {}) => ({
  value,
  n,
  status: "assessed",
  rule: "assessed_trial_mean",
  total_trials: n,
  error_trials: 0,
  trials: Array(n).fill(null),
  ...extra,
});
const trial = (number, scores) => ({
  trial_number: number,
  status: "completed",
  output: "echo",
  error: null,
  scores,
  cost_usd: null,
  wall_ms: 12,
  cost: null,
  latency_ms: 12,
  trace_id: null,
  result_id: `fc18275e-f701-4219-8249-abcbdaec151${number}`,
  carried: false,
  availability: null,
});
const serverRow = (trials, scores, extra = {}) => ({
  example_id: EXAMPLE,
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
      result_id: trials[0].result_id,
      trials: trials.length,
      trials_detail: trials,
      trace_ids: trials.map(() => null),
      cost_usd: null,
      cost: null,
      latency_ms: 12,
      carried: false,
      feedback_row_id: null,
      ...extra,
    },
  },
});
const answer = (row) => ({
  data: {
    status: true,
    result: {
      total: 1,
      rows: [row],
      summary: SUMMARY,
      pagination: { page: 0, has_more: false },
      scope: { complete: true, selection_id: "s" },
    },
  },
});
const ONE_TRY = serverRow(
  [
    trial(1, {
      [JUDGE]: trialScore(0, { eval_trace_id: TRACE }),
      [GRADE]: trialScore(0.5),
      [FLAWS]: trialScore(0.5, { display: "Rude, Slow" }),
      [CLOSE]: trialScore(0.42),
    }),
  ],
  {
    [JUDGE]: cellScore(0, 1, {
      override: {
        value: "Passed",
        explanation: "The answer is right.",
        at: "2026-12-24T10:00:00+00:00",
        user_name: "Asha",
      },
    }),
    [GRADE]: cellScore(0.5),
    [FLAWS]: cellScore(0.5, 1, { display: "Rude, Slow" }),
    [CLOSE]: cellScore(0.42),
  },
);
const TWO_TRIES = serverRow(
  [
    trial(1, {
      [JUDGE]: trialScore(1),
      [GRADE]: trialScore(1),
      [FLAWS]: trialScore(0.5, { display: "Rude, Slow" }),
    }),
    trial(2, {
      [JUDGE]: trialScore(0),
      [GRADE]: trialScore(0),
      [FLAWS]: trialScore(0, { display: "Slow" }),
    }),
  ],
  {
    [JUDGE]: cellScore(0.5, 2),
    [GRADE]: cellScore(0.5, 2),
    [FLAWS]: cellScore(0.25, 2),
  },
);

const VIEW = { runIds: [RUN], baselineId: undefined, pills: [], show: "all" };

beforeEach(() => {
  axios.get.mockReset();
});

describe("The downloads", () => {
  const read = async (row) => {
    axios.get.mockResolvedValue(answer(row));
    const built = resultsRecords(await fetchResultsExport(DATASET, VIEW));
    const [flat] = built.flatRows;
    const file = resultsFile({
      format: "json",
      ...built,
      meta: resultsMeta({ view: VIEW, summary: SUMMARY, scope: "all" }),
      nameParts: ["results"],
    });
    const json = JSON.parse(file.data);
    return {
      row: [flat.row, json.rows[0].row],
      cell: (key) => flat[`#1 e:${key}`],
      run: json.rows[0].runs["#1"],
      meta: json.meta,
    };
  };

  it("name the row by its number on the page: `row_order` counts from 0", async () => {
    expect((await read(ONE_TRY)).row).toEqual([1, 1]);
  });

  it("say Failed and the picked labels, and keep a number that is a score", async () => {
    const { cell, run } = await read(ONE_TRY);
    expect(cell(JUDGE)).toBe("Failed");
    expect(cell(GRADE)).toBe("Partial");
    expect(cell(FLAWS)).toBe("Rude, Slow");
    expect(cell(CLOSE)).toBe(0.42);
    // The JSON keeps the number next to the words.
    expect(run.evals.Judge).toMatchObject({ value: 0, display: "Failed" });
    expect(run.evals.Closeness).toMatchObject({ value: 0.42, display: null });
  });

  it("say Passed", async () => {
    const row = structuredClone(ONE_TRY);
    row.results[RUN].scores[JUDGE].value = 1;
    expect((await read(row)).cell(JUDGE)).toBe("Passed");
  });

  it("keep the number of tries that disagree and name each try's own", async () => {
    const { cell, run } = await read(TWO_TRIES);
    expect(cell(JUDGE)).toBe(0.5);
    expect(cell(GRADE)).toBe(0.5);
    expect(cell(FLAWS)).toBe(0.25);
    expect(run.trials_detail.map((t) => t.trial)).toEqual([1, 2]);
    const words = (name) => run.trials_detail.map((t) => t.evals[name].display);
    expect(words("Judge")).toEqual(["Passed", "Failed"]);
    expect(words("Grade")).toEqual(["Good", "Bad"]);
    expect(words("Flaws")).toEqual(["Rude, Slow", "Slow"]);
  });

  it("carry the comment of a human correction and the evaluator's version", async () => {
    const { run, meta } = await read(ONE_TRY);
    expect(run.evals.Judge.human_override).toEqual({
      value: "Passed",
      comment: "The answer is right.",
      at: "2026-12-24T10:00:00+00:00",
    });
    expect(run.evals.Judge.evaluator_version).toBe("v2");
    expect(meta.eval_versions.Judge).toEqual({ "#1": "v2" });
  });
});

describe("The score card", () => {
  function Card({ of, trialNumber = 1 }) {
    const { data: row } = useResultRow(DATASET, VIEW, EXAMPLE);
    if (!row) return null;
    return (
      <ScoreCard
        def={METRICS.find((m) => m.key === of)}
        run={{ ...SUMMARY.runs[0], dataset_id: DATASET }}
        result={row.results[RUN]}
        trial={trialNumber}
        readOnly
      />
    );
  }
  const open = (row, of) => {
    axios.get.mockResolvedValue(answer(row));
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <Card of={of} />
      </QueryClientProvider>,
    );
  };

  it("names the evaluator's version", async () => {
    open(ONE_TRY, CLOSE);
    expect(await screen.findByText("Closeness v2")).toBeInTheDocument();
  });

  it("opens the evaluator's trace of a score that has one", async () => {
    open(ONE_TRY, JUDGE);
    fireEvent.click(await screen.findByRole("button", { name: "Eval trace" }));
    expect(screen.getByTestId("trace-drawer")).toHaveTextContent(TRACE);
  });

  it("offers no trace for a score without one", async () => {
    open(ONE_TRY, CLOSE);
    await screen.findByText("Closeness v2");
    expect(screen.queryByText("Eval trace")).not.toBeInTheDocument();
  });

  it("shows the picked labels", async () => {
    open(ONE_TRY, FLAWS);
    expect(await screen.findByTestId("score-card-value")).toHaveTextContent(
      "Rude, Slow",
    );
  });

  it("numbers the tries and shows what each one picked", async () => {
    open(TWO_TRIES, FLAWS);
    expect(await screen.findByText("Rude, Slow")).toBeInTheDocument();
    expect(screen.getByText("Slow")).toBeInTheDocument();
    expect(screen.getByText("1")).toBeInTheDocument();
    expect(screen.getByText("2")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("undefined");
  });
});

describe("The grid", () => {
  const context = {
    defsByKey: Object.fromEntries(METRICS.map((m) => [m.key, m])),
    runsById: { [RUN]: { run_id: RUN, status: "Completed" } },
    rowHeight: 104,
  };

  it("shows the picked labels, and the number of an older run", () => {
    const { rerender } = render(
      <ScoreCellRenderer
        data={ONE_TRY}
        context={context}
        runId={RUN}
        metricKey={FLAWS}
      />,
    );
    expect(screen.getByText("Rude, Slow")).toBeInTheDocument();
    const old = structuredClone(ONE_TRY);
    delete old.results[RUN].scores[FLAWS].display;
    rerender(
      <ScoreCellRenderer
        data={old}
        context={context}
        runId={RUN}
        metricKey={FLAWS}
      />,
    );
    expect(screen.getByText("0.50")).toBeInTheDocument();
  });

  it("shows the text of an agent's cut answer", () => {
    render(
      <OutputCell
        data={serverRow(
          [trial(1, {})],
          {},
          {
            output: { response: 'He said "yes".\nThen left…' },
            output_truncated: true,
          },
        )}
        context={context}
        runId={RUN}
      />,
    );
    expect(document.body.textContent).toContain('He said "yes".\nThen left…');
    expect(document.body.textContent).not.toContain("response");
  });
});

describe("Use output as expected value", () => {
  const plan = (output, expected) =>
    expectedPlanOf({
      rows: [
        {
          example_id: EXAMPLE,
          expected: { value: expected },
          results: { [RUN]: { output, output_truncated: true } },
        },
      ],
      exampleIds: [EXAMPLE],
      runId: RUN,
    });

  it("does not count a cut output as a change when its start is equal", () => {
    expect(plan("A long…", "A long answer").unsure).toHaveLength(1);
    const agent = plan({ response: "A long…" }, { response: "A long answer" });
    expect(agent.unsure).toHaveLength(1);
    expect(agent.change).toHaveLength(0);
  });

  it("counts an agent's cut output that starts differently as a change", () => {
    const agent = plan({ response: "Other…" }, { response: "A long answer" });
    expect(agent.change).toHaveLength(1);
  });
});
