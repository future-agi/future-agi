/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import ComparePanel from "../ComparePanel";
import TrainJudgePanel from "../TrainJudgePanel";
import { COMPARE_POLL_MS } from "../alignmentApi";

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/sections/evals/components/ModelSelector", () => ({
  default: ({ model, onModelChange }) => (
    <input
      aria-label="Judge model"
      value={model}
      onChange={(e) => onModelChange({ value: e.target.value })}
    />
  ),
}));
const notify = vi.hoisted(() => vi.fn());
vi.mock("notistack", async (original) => ({
  ...(await original()),
  useSnackbar: () => ({ enqueueSnackbar: notify }),
}));

const TEMPLATE = "10000000-0000-4000-8000-000000000001";
const KEY =
  "20000000-0000-4000-8000-000000000001:30000000-0000-4000-8000-000000000001";
const ROWS = [1, 2, 3, 4].map((n) => `40000000-0000-4000-8000-00000000000${n}`);
const AGREEMENT = endpoints.develop.w7.agreement(TEMPLATE);
const VERSIONS = endpoints.develop.eval.createEvalVersion(TEMPLATE);
const OTHER = "gpt-4o";

// agreementReportForView of EvalAgreementReport.
const report = {
  source_key: KEY,
  source: {
    dataset_id: "50000000-0000-4000-8000-000000000001",
    dataset_name: "Support",
    binding_name: "Grounded",
  },
  n: 4,
  judge_model: "turing_large",
  editable: true,
  instructions_current: true,
};

// statistics() in eval_agreement_stats.py.
const stats = (n, accuracy) => ({
  n,
  numeric: false,
  accuracy: n ? accuracy : null,
  kappa: n ? 0.5 : null,
  labels: n ? ["Failed", "Passed"] : [],
  matrix: n
    ? [
        [1, 1],
        [0, n - 2],
      ]
    : [],
  per_label: [],
  mad: null,
  spearman: null,
});
// build_compare_report() in eval_agreement.py.
const compare = ({ total = 4, running = 0, failed = 0, scored }) => ({
  judge_model: OTHER,
  binding_id: scored + running + failed ? "60000000" : null,
  evaluation_name: scored + running + failed ? `Grounded (${OTHER})` : null,
  coverage: {
    total,
    scored,
    running,
    failed,
    missing: total - scored - running - failed,
  },
  ...stats(scored, 0.75),
  current: { judge_model: "turing_large", ...stats(scored, 0.5) },
  judge_vs_judge: {
    agreement: scored ? 0.5 : null,
    kappa: scored ? 0.1 : null,
    differ_rows: scored ? [ROWS[1]] : [],
    n: scored,
  },
});
const answer = (result) => ({ data: { status: true, result } });
const training = {
  eval_name: "grounded",
  dataset_name: "Support",
  version_number: 2,
  instructions: "Is {{output}} right?",
  instructions_from: "prompt",
  seed: "3",
  shares: { train: 50, validation: 0, test: 50 },
  split: { train: ROWS.slice(0, 2), validation: [], test: ROWS.slice(2) },
  rows: ROWS.map((row_id, i) => ({
    row_id,
    row_no: i + 1,
    split: i < 2 ? "train" : "test",
    user: `<output>${i === 2 ? "Answer  0" : `answer ${i}`}</output>`,
    assistant: `{"explanation": "why ${i}", "result": "Pass"}`,
    rationale: `why ${i}`,
    human: "Passed",
    judge: "Passed",
  })),
};

let comparisons;
let reads;
beforeEach(() => {
  vi.clearAllMocks();
  comparisons = [compare({ scored: 0 })];
  reads = [];
  axios.get.mockImplementation(async (url, config) => {
    if (url !== AGREEMENT) return { data: { results: [] } };
    reads.push(config.params);
    if (config.params.include === "training") return answer({ training });
    const next = comparisons.length > 1 ? comparisons.shift() : comparisons[0];
    return answer({ sources: [], report: { compare: next } });
  });
});

const mount = (ui) =>
  render(ui, {
    queryClient: new QueryClient({
      defaultOptions: { queries: { retry: false } },
    }),
  });
const pick = (model) =>
  fireEvent.change(screen.getByLabelText("Judge model"), {
    target: { value: model },
  });
const click = (id) => fireEvent.click(screen.getByTestId(id));

describe("Compare with another judge", () => {
  const open = async () => {
    mount(<ComparePanel templateId={TEMPLATE} report={report} />);
    pick(OTHER);
    click("w7-compare-run");
    await screen.findByTestId("w7-coverage");
  };

  it("reads stored scores for free and shows none that are not there", async () => {
    await open();
    expect(reads).toEqual([{ source: KEY, compare_judge_model: OTHER }]);
    expect(axios.post).not.toHaveBeenCalled();
    expect(screen.getByTestId("w7-coverage")).toHaveTextContent(
      "gpt-4o has a stored score for 0 of 4 labelled rows",
    );
    expect(screen.queryByText(/vs reviewers|Accuracy/)).toBeNull();
    expect(screen.getByTestId("w7-compare")).not.toHaveTextContent(
      /billed|judge calls|\$/,
    );
  });

  it("scores the missing rows only after the confirm that says the cost", async () => {
    comparisons = [
      compare({ scored: 1 }),
      compare({ scored: 1, running: 3 }),
      compare({ scored: 4 }),
    ];
    axios.post.mockResolvedValue(
      answer({
        binding_id: "60000000",
        evaluation_name: `Grounded (${OTHER})`,
        judge_model: OTHER,
        queued: 3,
      }),
    );
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await open();
      expect(screen.getByTestId("w7-compare-score")).toHaveTextContent(
        "Score 3 rows with gpt-4o",
      );
      click("w7-compare-score");
      expect(await screen.findByTestId("w7-compare-confirm")).toHaveTextContent(
        /^Score 3 labelled rows with gpt-4o · 3 judge calls · about \$.* saved as an evaluation on Support and charged like any evaluation run\.$/,
      );
      expect(axios.post).not.toHaveBeenCalled();
      click("w7-compare-confirm-go");
      await waitFor(() =>
        expect(axios.post).toHaveBeenCalledWith(AGREEMENT, {
          source: KEY,
          compare_judge_model: OTHER,
          rescore: false,
        }),
      );
      await waitFor(() =>
        expect(screen.getByTestId("w7-coverage")).toHaveTextContent(
          "3 being scored",
        ),
      );
      expect(screen.getByTestId("w7-compare-rescore")).toBeDisabled();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(COMPARE_POLL_MS + 100);
      });
      await waitFor(() =>
        expect(screen.getByTestId("w7-coverage")).toHaveTextContent(
          "a stored score for 4 of 4 labelled rows",
        ),
      );
    } finally {
      vi.useRealTimers();
    }
    expect(screen.getByText("gpt-4o vs reviewers")).toBeInTheDocument();
    expect(screen.getByText("Accuracy 75% · κ 0.50 · n 4")).toBeInTheDocument();
    expect(
      screen.getByText("turing_large (current) vs reviewers"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("w7-jvj")).toHaveTextContent(
      "Judge vs judge: 50% agree · κ 0.10 · 1 row differs",
    );
    expect(screen.queryByTestId("w7-compare-score")).toBeNull();
  });

  it("shows the server's reason when it refuses, and offers the rows again", async () => {
    const message = "AI credits are used up.";
    // GeneralMethods.usage_limit_response, as src/utils/axios rejects with it.
    axios.post.mockRejectedValue({
      status: false,
      code: "USAGE_LIMIT",
      message,
      detail: message,
      result: message,
      error_code: "USAGE_LIMIT",
      statusCode: 402,
    });
    await open();
    click("w7-compare-score");
    await screen.findByTestId("w7-compare-confirm");
    click("w7-compare-confirm-go");
    expect(await screen.findByTestId("w7-compare-error")).toHaveTextContent(
      message,
    );
    await waitFor(() =>
      expect(screen.getByTestId("w7-compare-score")).toBeEnabled(),
    );
  });

  it("does not compare a judge with itself, nor an evaluator without one", () => {
    const { unmount } = mount(
      <ComparePanel templateId={TEMPLATE} report={report} />,
    );
    pick("turing_large");
    expect(screen.getByTestId("w7-compare-run")).toBeDisabled();
    unmount();
    mount(
      <ComparePanel
        templateId={TEMPLATE}
        report={{ ...report, judge_model: null }}
      />,
    );
    expect(screen.queryByTestId("w7-compare")).toBeNull();
  });
});

describe("Train a smaller judge", () => {
  const prepare = async (props = {}) => {
    mount(
      <TrainJudgePanel
        templateId={TEMPLATE}
        templateName="grounded"
        report={{ ...report, ...props }}
      />,
    );
    for (const [field, value] of [
      ["train", "50"],
      ["validation", "0"],
      ["test", "50"],
      ["seed", "3"],
    ])
      fireEvent.change(screen.getByTestId(`w7-train-${field}`), {
        target: { value },
      });
    click("w7-train-prepare");
    await screen.findByTestId("w7-train-plan");
  };

  it("writes the judge's inputs and the reviewers' verdict into the files", async () => {
    const blobs = [];
    vi.stubGlobal("Blob", function Blob(parts) {
      blobs.push(parts.join(""));
    });
    URL.createObjectURL = vi.fn(() => "blob:x");
    URL.revokeObjectURL = vi.fn();
    try {
      await prepare();
      click("w7-train-file-train");
    } finally {
      vi.unstubAllGlobals();
    }
    const lines = blobs[0]
      .trim()
      .split("\n")
      .map((l) => JSON.parse(l));
    expect(lines).toHaveLength(2);
    expect(lines[0].messages).toEqual([
      { role: "system", content: "Is {{output}} right?" },
      { role: "user", content: "<output>answer 0</output>" },
      {
        role: "assistant",
        content: '{"explanation":"why 0","result":"Pass"}',
      },
    ]);
  });

  it("checks a tuned model on the test rows, then makes it the judge with that check", async () => {
    comparisons = [
      compare({ total: 2, scored: 0 }),
      compare({ total: 2, scored: 2 }),
    ];
    axios.post.mockImplementation(async (url) =>
      url === VERSIONS
        ? answer({
            id: "70000000",
            version_number: 3,
            is_default: true,
            test_mapping: null,
          })
        : answer({
            binding_id: "60000000",
            evaluation_name: "x",
            judge_model: OTHER,
            queued: 2,
          }),
    );
    await prepare();
    pick(OTHER);
    click("w7-tuned-run");
    await screen.findByTestId("w7-coverage");
    const split = {
      train_share: 50,
      validation_share: 0,
      test_share: 50,
      seed: "3",
      split: "test",
      leave_out_leaked: false,
    };
    expect(reads.at(-1)).toEqual({
      source: KEY,
      compare_judge_model: OTHER,
      ...split,
    });
    expect(screen.getByTestId("w7-tuned-use")).toBeDisabled();

    click("w7-tuned-score");
    await screen.findByTestId("w7-tuned-confirm");
    click("w7-tuned-confirm-go");
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(AGREEMENT, {
        source: KEY,
        compare_judge_model: OTHER,
        rescore: false,
        ...split,
      }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("w7-tuned-use")).toBeEnabled(),
    );
    click("w7-tuned-use");
    await screen.findByTestId("w7-tuned-saved");
    expect(axios.post.mock.calls.at(-1)).toEqual([
      VERSIONS,
      {
        model: OTHER,
        config_snapshot: {
          model: OTHER,
          checked_on: {
            split: "test",
            seed: "3",
            shares: { train: 50, validation: 0, test: 50 },
            model: OTHER,
            n: 2,
            accuracy: 0.75,
            kappa: 0.5,
            vs: { model: "turing_large", accuracy: 0.5, kappa: 0.5 },
            saved_at: expect.any(String),
          },
        },
      },
    ]);
    expect(screen.getByTestId("w7-tuned-saved")).toHaveTextContent(
      "grounded v3 judges with gpt-4o. Evaluations that are already on a dataset keep the judge they were added with.",
    );
  });

  it("leaves a test row with a train row's input out of the file and the check", async () => {
    await prepare();
    expect(screen.getByTestId("w7-train-plan")).toHaveTextContent(
      "1 test row has the same input as a train row (Row 3)",
    );
    click("w7-train-leave-out-test");
    pick(OTHER);
    click("w7-tuned-run");
    await screen.findByTestId("w7-coverage");
    expect(reads.at(-1)).toMatchObject({
      split: "test",
      leave_out_leaked: true,
    });
  });

  it("offers no version of a built-in evaluator", async () => {
    comparisons = [compare({ total: 2, scored: 2 })];
    await prepare({ editable: false });
    pick(OTHER);
    click("w7-tuned-run");
    await screen.findByTestId("w7-coverage");
    expect(screen.queryByTestId("w7-tuned-use")).toBeNull();
    expect(screen.getByTestId("w7-tuned-check")).toHaveTextContent(
      "grounded is built in and has no versions of its own.",
    );
  });

  it("offers no version when the evaluator now has other instructions", async () => {
    comparisons = [compare({ total: 2, scored: 2 })];
    await prepare({ instructions_current: false });
    pick(OTHER);
    click("w7-tuned-run");
    await screen.findByTestId("w7-coverage");
    expect(screen.queryByTestId("w7-tuned-use")).toBeNull();
    expect(screen.getByTestId("w7-tuned-check")).toHaveTextContent(
      "The instructions of grounded changed after this evaluation was added to the dataset",
    );
  });
});
