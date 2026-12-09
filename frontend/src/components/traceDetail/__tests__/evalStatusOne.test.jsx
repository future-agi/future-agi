// One eval status everywhere: the Evals tab row and the Trace Tree read an
// eval's status through the same reader, so a row reading "Error" is never
// counted as a pass by the tree, and a passed eval never reads "Error".
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import TraceTreeV2 from "../TraceTreeV2";
import EvalsTabView, { collectAllEvalsFromEntry } from "../EvalsTabView";
import { collectSubtreeEvals, evalStatusOf } from "../evalScores";

vi.mock("src/components/iconify", () => ({ default: () => null }));

// The gdqafa trace as trace detail returns it: the seeded eval ran on every
// span; on the root it errored (its mapped input exists only on the child),
// on the child it passed.
const gdqafaTrace = () => ({
  observation_span: {
    id: "root-span",
    name: "Answer refund question",
    observation_type: "chain",
    latency_ms: 1200,
  },
  eval_scores: [
    {
      eval_config_id: "cfg-grounded",
      eval_name: "Answer is grounded",
      output_type: "Pass/Fail",
      score: null,
      score_label: null,
      result: null,
      status: "errored",
      error: true,
      error_message:
        "No input received for any of 'output'. Please check your inputs.",
      explanation:
        "No input received for any of 'output'. Please check your inputs.",
      skipped: false,
    },
  ],
  children: [
    {
      observation_span: {
        id: "child-span",
        name: "llm.generate_answer",
        observation_type: "llm",
        latency_ms: 800,
      },
      eval_scores: [
        {
          eval_config_id: "cfg-grounded",
          eval_name: "Answer is grounded",
          output_type: "Pass/Fail",
          score: 100,
          result: true,
          status: "completed",
          error: false,
          skipped: false,
        },
      ],
      children: [],
    },
  ],
});

const treeItem = (name) => screen.getByRole("treeitem", { name });

describe("evalStatusOf — the one status reader", () => {
  it.each([
    ["pass", { result: true, score: 100, status: "completed" }],
    ["pass", { score: 80 }],
    ["fail", { result: false, score: 0, status: "completed" }],
    ["fail", { score: 65, result: false }],
    ["error", { error: true, score: null, result: null, status: "errored" }],
    ["error", { status: "errored" }],
    // Legacy trace rows write the error into `result`.
    ["error", { result: "ERROR", score: 100 }],
    // A stale pass beside an error flag is still an error, never a pass.
    ["error", { error: true, result: true, score: 100 }],
    ["skipped", { skipped: true, status: "skipped" }],
    ["skipped", { status: "skipped", skipped_reason: "no expected value" }],
    ["running", { status: "running" }],
    ["pending", { status: "pending" }],
    ["na", { status: "na" }],
    ["not_reached", { status: "not_reached" }],
    ["none", { score: null, result: null }],
  ])("reads %s from %j", (expected, ev) => {
    expect(evalStatusOf(ev)).toBe(expected);
  });
});

describe("gdqafa: the root row reads Error and the tree agrees", () => {
  it("the tree does not report the errored root eval as 1 of 1 passed", () => {
    render(<TraceTreeV2 spans={[gdqafaTrace()]} onSelectSpan={vi.fn()} />);

    const root = within(treeItem(/Answer refund question/));
    expect(root.queryByText("1 of 1 passed")).not.toBeInTheDocument();
    expect(root.getByText("1 of 2 passed", { exact: true })).toBeVisible();
    expect(collectSubtreeEvals(gdqafaTrace())).toEqual({
      pass: 1,
      fail: 0,
      error: 1,
      total: 2,
    });
  });

  it("the Evals tab shows the same count, the root row Error and the child row Pass", () => {
    const rows = collectAllEvalsFromEntry(gdqafaTrace());
    render(<EvalsTabView evals={rows} />);

    expect(screen.getByText("1 of 2 passed", { exact: true })).toBeVisible();
    expect(screen.getByText("1 errored", { exact: true })).toBeVisible();
    expect(screen.getByText("Error", { exact: true })).toBeVisible();
    expect(screen.getByText("Pass", { exact: true })).toBeVisible();
  });
});

// One eval on a child span, per status: the row's Score cell and the tree
// chip of that span must say the same thing.
describe.each([
  {
    status: "pass",
    ev: { output_type: "Pass/Fail", result: true, score: 100 },
    row: "Pass",
    tree: "1 passed",
  },
  {
    status: "fail",
    ev: { output_type: "Pass/Fail", result: false, score: 0 },
    row: "Fail",
    tree: "1 failed",
  },
  {
    status: "error",
    ev: { error: true, status: "errored", score: null, result: null },
    row: "Error",
    tree: "1 errored",
  },
  {
    status: "skipped",
    ev: { skipped: true, status: "skipped", score: null, result: null },
    row: "Skipped",
    tree: null,
  },
  {
    status: "running",
    ev: { status: "running", score: null, result: null },
    // A running eval's Score cell is a loading skeleton, no verdict word.
    row: null,
    tree: null,
  },
])("a $status eval", ({ ev, row, tree }) => {
  const trace = () => ({
    observation_span: { id: "root", name: "Root step", latency_ms: 10 },
    eval_scores: [],
    children: [
      {
        observation_span: { id: "s1", name: "Evaluated step", latency_ms: 5 },
        eval_scores: [{ eval_name: "Check", eval_config_id: "c1", ...ev }],
        children: [],
      },
    ],
  });

  it(`reads ${row ?? "no verdict word"} in the Evals tab row`, () => {
    render(<EvalsTabView evals={collectAllEvalsFromEntry(trace())} />);
    const cell = screen.getByTestId("eval-score-cell");
    for (const word of ["Pass", "Fail", "Error", "Skipped"]) {
      if (word === row) {
        expect(within(cell).getByText(word, { exact: true })).toBeVisible();
      } else {
        expect(within(cell).queryByText(word)).not.toBeInTheDocument();
      }
    }
  });

  it(`labels the tree chip ${tree ?? "with no count"}`, () => {
    render(<TraceTreeV2 spans={[trace()]} onSelectSpan={vi.fn()} />);
    const item = within(treeItem(/Evaluated step/));
    for (const label of ["1 passed", "1 failed", "1 errored"]) {
      if (label === tree) {
        expect(item.getByText(label, { exact: true })).toBeVisible();
      } else {
        expect(item.queryByText(label)).not.toBeInTheDocument();
      }
    }
  });
});
