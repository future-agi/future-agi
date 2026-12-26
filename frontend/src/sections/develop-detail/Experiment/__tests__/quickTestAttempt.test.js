// The quick test's attempt, read back after the run ends. R1 (datasets runs
// with include=quick_tests) says when the run is over: the run is found by
// its run_id (R1 reports a native quick test as kind "execution", so the
// kind cannot find it) and is over once runOutcomeKey is terminal. R3 (one
// example, full=true, baseline=none) holds the attempt: cell =
// rows[0].results[run_id], t = cell.trials_detail[0], and summary.metrics
// name the evals (results_grid.py trial_record / result_cell).
import { describe, expect, it } from "vitest";
import { runOutcomeKey } from "src/sections/common/Runs/runStatus";
import {
  QUICK_TEST_POLL_MS,
  isQuickTestDone,
  quickTestAttemptOf,
  quickTestCellOf,
  quickTestRunOf,
} from "../quickTestAttempt";

const RUN = "run-quick";
const METRICS = [
  { key: "eval:polite_reply", name: "Polite reply", type: "eval" },
  { key: "check:order_found", name: "Order found", type: "check" },
  { key: "eval:not_scored", name: "Not scored", type: "eval" },
];
const TRIAL = {
  trial_number: 1,
  status: "completed",
  output: "Your refund was sent to the original payment method.",
  error: null,
  scores: {
    "eval:polite_reply": {
      value: 1,
      status: "completed",
      passed: true,
      explanation: "Polite and brief",
    },
    "check:order_found": {
      value: 0,
      status: "completed",
      passed: false,
      explanation: "No order id in the reply",
    },
  },
  cost_usd: 0.0012,
  wall_ms: 840,
  trace_id: "trace-1",
};
const CELL = {
  status: "completed",
  output: "Your refund was sent",
  scores: {},
  error: null,
  trials_detail: [TRIAL],
  trace_ids: ["trace-1"],
  trace_summary: [{ status: "completed", trial_number: 1, carried: false }],
  cost_usd: 0.0012,
  latency_ms: 840,
};

describe("quickTestAttemptOf", () => {
  it("reads an agent's stored output ports as text", () => {
    // An agent run records the graph's output payload, {"<port>": value}.
    const outputOf = (output) =>
      quickTestAttemptOf(
        { ...CELL, output, trials_detail: [{ ...TRIAL, output }] },
        { metrics: [] },
      ).output;
    expect(outputOf({ response: "Refund sent." })).toBe("Refund sent.");
    expect(outputOf({ reply: "Refund sent.", route: "billing" })).toBe(
      '{"reply":"Refund sent.","route":"billing"}',
    );
    expect(outputOf("Refund sent.")).toBe("Refund sent.");
    expect(outputOf(null)).toBeNull();
  });

  it("maps the full R3 cell and the summary metrics to the attempt", () => {
    const attempt = quickTestAttemptOf(CELL, { metrics: METRICS });
    expect(attempt).toMatchObject({
      output: "Your refund was sent to the original payment method.",
      trace_id: "trace-1",
      trace_summary: { status: "completed", trial_number: 1, carried: false },
      cost_usd: 0.0012,
      wall_ms: 840,
      evals: [
        {
          key: "eval:polite_reply",
          name: "Polite reply",
          type: "eval",
          passed: true,
          reason: "Polite and brief",
        },
        {
          key: "check:order_found",
          name: "Order found",
          type: "check",
          passed: false,
          reason: "No order id in the reply",
        },
        {
          key: "eval:not_scored",
          name: "Not scored",
          type: "eval",
          passed: null,
          reason: null,
        },
      ],
    });
    expect(attempt.error ?? null).toBeNull();
  });

  it("words a failed evaluation's stored text itself, without a plan", () => {
    // results_grid.py trial scores: the stored text is raw under "error".
    const reasonOf = (explanation) =>
      quickTestAttemptOf(
        {
          ...CELL,
          trials_detail: [
            {
              ...TRIAL,
              scores: {
                "eval:polite_reply": {
                  value: null,
                  status: "error",
                  passed: null,
                  explanation,
                },
              },
            },
          ],
        },
        { metrics: METRICS },
      ).evals[0].reason;
    expect(
      reasonOf(
        "Rate limit reached. Please try again later or upgrade your plan.",
      ),
    ).toBe("The evaluation failed: Rate limit reached. Try again later.");
    expect(reasonOf('Traceback: File "/app/x.py", line 3')).toBe(
      "The evaluation failed.",
    );
  });

  it("falls back to the cell's trace, spend and latency", () => {
    const attempt = quickTestAttemptOf(
      {
        ...CELL,
        trials_detail: [
          {
            ...TRIAL,
            trace_id: undefined,
            cost_usd: undefined,
            wall_ms: undefined,
          },
        ],
        trace_ids: ["trace-cell"],
        cost_usd: 0.004,
        latency_ms: 1200,
      },
      { metrics: [] },
    );
    expect(attempt).toMatchObject({
      trace_id: "trace-cell",
      cost_usd: 0.004,
      wall_ms: 1200,
      evals: [],
    });
  });

  it("says why the try failed and has no trace when none was stored", () => {
    const failed = quickTestAttemptOf(
      {
        ...CELL,
        status: "error",
        error: null,
        trace_ids: [],
        trials_detail: [
          {
            ...TRIAL,
            status: "error",
            output: null,
            scores: {},
            trace_id: null,
            error: { message: "Provider timed out" },
          },
        ],
      },
      { metrics: METRICS },
    );
    expect(failed.error).toBe("Provider timed out");
    expect(failed.trace_id ?? null).toBeNull();
    expect(failed.evals.map((e) => e.passed)).toEqual([null, null, null]);

    const coded = quickTestAttemptOf(
      {
        ...CELL,
        error: "The model call failed on every try.",
        trials_detail: [
          { ...TRIAL, status: "error", error: { message: "raw detail" } },
        ],
      },
      { metrics: [] },
    );
    expect(coded.error).toBe("The model call failed on every try.");
  });
});

describe("quickTestCellOf", () => {
  it("reads the run's cell of the one R3 row", () => {
    const result = {
      rows: [{ example_id: "ex-1", results: { [RUN]: CELL } }],
      summary: { metrics: METRICS },
    };
    expect(quickTestCellOf(result, RUN)).toBe(CELL);
    expect(quickTestCellOf(result, "another-run") ?? null).toBeNull();
    expect(quickTestCellOf({ rows: [] }, RUN) ?? null).toBeNull();
  });
});

describe("the poll step", () => {
  const MINE = { run_id: RUN, kind: "execution", listed: false };

  it("reads the run detail header as a run with its errored rows", () => {
    const header = {
      id: RUN,
      status: "completed",
      item_counts: { completed: 2, failed: 1, not_started: 0 },
    };
    expect(quickTestRunOf(header)).toEqual({
      run_id: RUN,
      status: "completed",
      progress: { errors: 1, done: 3 },
    });
    expect(quickTestRunOf(undefined) ?? null).toBeNull();
    expect(quickTestRunOf("nope") ?? null).toBeNull();
  });

  it("reads a run whose every row failed as failed, not completed", () => {
    const run = quickTestRunOf({
      id: RUN,
      status: "completed",
      item_counts: { completed: 0, failed: 1 },
    });
    expect(isQuickTestDone(run)).toBe(true);
    expect(runOutcomeKey(run)).toBe("Failed");
  });

  it("is done once the run's outcome is terminal", () => {
    ["Completed", "PartialCompleted", "Failed", "Cancelled"].forEach((status) =>
      expect(isQuickTestDone({ ...MINE, status }), status).toBe(true),
    );
    ["NotStarted", "Queued", "Running", "ExperimentEvaluation"].forEach(
      (status) =>
        expect(isQuickTestDone({ ...MINE, status }), status).toBe(false),
    );
    // Backend words are read like every run chip reads them.
    expect(isQuickTestDone({ ...MINE, status: "error" })).toBe(true);
    // Not listed yet: keep polling.
    expect(isQuickTestDone(null)).toBe(false);
    expect(isQuickTestDone(undefined)).toBe(false);
  });

  it("polls about once a second", () => {
    expect(QUICK_TEST_POLL_MS).toBeGreaterThanOrEqual(500);
    expect(QUICK_TEST_POLL_MS).toBeLessThanOrEqual(2000);
  });
});
