import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import EvalsTabView, { collectAllEvalsFromEntry } from "../EvalsTabView";
import BreakdownRow from "../EvalRollupSection/BreakdownRow";
import {
  collectSubtreeEvals,
  countEvalStatuses,
  evalSkipReason,
  evalSkipText,
  evalStatusOf,
  getOwnEvalScores,
} from "../evalScores";
import { evalSummaryLabel } from "../evalPassWording";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const WALK_SKIP_REASON = "missing required attribute: output.text";

// Exact four rows from SDK take gdqasdk6 (steps 8-9): every row is shown and
// counted without hiding by name.
const gdqasdk6Rows = () => [
  {
    id: "row-1",
    eval_config_id: "cfg-1",
    eval_name: "is_json-selfcheck",
    output_type: "Pass/Fail",
    result: true,
    score: 100,
    status: "completed",
    spanId: "span-root",
    spanName: "traced_run",
  },
  {
    id: "row-2",
    eval_config_id: "cfg-2",
    eval_name: "is_json-output.text",
    output_type: "Pass/Fail",
    result: null,
    score: null,
    status: "skipped",
    skipped: true,
    skipped_reason: WALK_SKIP_REASON,
    spanId: "span-root",
    spanName: "traced_run",
  },
  {
    id: "row-3",
    eval_config_id: "cfg-3",
    eval_name: "is_json",
    output_type: "Pass/Fail",
    result: true,
    score: 100,
    status: "completed",
    spanId: "span-root",
    spanName: "traced_run",
  },
  {
    id: "row-4",
    eval_config_id: "cfg-4",
    eval_name: "is_json-output.value",
    output_type: "Pass/Fail",
    result: true,
    score: 100,
    status: "completed",
    spanId: "span-root",
    spanName: "traced_run",
  },
];

describe("EvalsTabView header count and skipped reason", () => {
  it("shows all four gdqasdk6 rows, counts 3 of 3 passed · 1 skipped, and shows the skip reason", () => {
    render(<EvalsTabView evals={gdqasdk6Rows()} />);

    expect(screen.getByText("is_json-selfcheck")).toBeVisible();
    expect(screen.getByText("is_json-output.text")).toBeVisible();
    expect(screen.getByText("is_json")).toBeVisible();
    expect(screen.getByText("is_json-output.value")).toBeVisible();

    expect(screen.getByText("3 of 3 passed · 1 skipped")).toBeVisible();
    expect(screen.queryByText(/^3 of 3 passed$/)).not.toBeInTheDocument();
    expect(screen.queryByText(/evaluated passed/)).not.toBeInTheDocument();

    expect(
      screen.getByText(`Skipped · ${WALK_SKIP_REASON}`),
    ).toBeVisible();
  });

  it("keeps all four rows when collecting evals from a span entry", () => {
    const entry = {
      observation_span: {
        id: "span-root",
        name: "traced_run",
        observation_type: "chain",
      },
      eval_scores: gdqasdk6Rows(),
      children: [],
    };

    const collected = collectAllEvalsFromEntry(entry);
    expect(collected.map((row) => row.eval_name)).toEqual([
      "is_json-selfcheck",
      "is_json-output.text",
      "is_json",
      "is_json-output.value",
    ]);
    expect(getOwnEvalScores(entry)).toHaveLength(4);
    expect(collectSubtreeEvals(entry)).toEqual({
      pass: 3,
      fail: 0,
      error: 0,
      total: 3,
    });

    render(<EvalsTabView evals={collected} />);
    expect(screen.getByText("3 of 3 passed · 1 skipped")).toBeVisible();
  });

  it("formats pending and running rows as pending rather than without a verdict", () => {
    const rows = [
      {
        id: "p1",
        eval_name: "is_json",
        result: true,
        score: 100,
        status: "completed",
        spanId: "span-root",
      },
      {
        id: "p2",
        eval_name: "tone",
        result: true,
        score: 100,
        status: "completed",
        spanId: "span-root",
      },
      {
        id: "s1",
        eval_name: "is_json-output.text",
        status: "skipped",
        skipped: true,
        skipped_reason: WALK_SKIP_REASON,
        spanId: "span-root",
      },
      {
        id: "r1",
        eval_name: "faithfulness",
        status: "running",
        score: null,
        result: null,
        spanId: "span-root",
      },
      {
        id: "q1",
        eval_name: "groundedness",
        status: "pending",
        score: null,
        result: null,
        spanId: "span-root",
      },
    ];

    expect(countEvalStatuses(rows)).toEqual({
      pass: 2,
      fail: 0,
      error: 0,
      skipped: 1,
      pending: 2,
      withoutVerdict: 0,
      total: 2,
    });

    render(<EvalsTabView evals={rows} />);
    expect(
      screen.getByText("2 of 2 passed · 1 skipped · 2 pending"),
    ).toBeVisible();
    expect(screen.queryByText(/without a verdict/)).not.toBeInTheDocument();
  });

  it("shows skipped or pending counts alone when zero rows finished with a verdict", () => {
    expect(
      evalSummaryLabel({ pass: 0, total: 0, skipped: 1, pending: 0 }),
    ).toBe("1 skipped");
    expect(
      evalSummaryLabel({ pass: 0, total: 0, skipped: 0, pending: 2 }),
    ).toBe("2 pending");

    render(
      <EvalsTabView
        evals={[
          {
            id: "r1",
            eval_name: "faithfulness",
            status: "running",
            score: null,
            result: null,
            spanId: "span-root",
          },
          {
            id: "q1",
            eval_name: "groundedness",
            status: "pending",
            score: null,
            result: null,
            spanId: "span-root",
          },
        ]}
      />,
    );
    expect(screen.getByText("2 pending")).toBeVisible();
  });

  it.each([
    [
      "skipped_reason",
      {
        skipped: true,
        status: "skipped",
        skipped_reason: WALK_SKIP_REASON,
      },
    ],
    [
      "skip_reason",
      {
        skipped: true,
        status: "skipped",
        skip_reason: WALK_SKIP_REASON,
      },
    ],
  ])("shows the exact skip reason inline from %s", (_field, overrides) => {
    render(
      <EvalsTabView
        evals={[
          {
            id: "row-skip",
            eval_name: "is_json-output.text",
            output_type: "Pass/Fail",
            score: null,
            result: null,
            spanId: "span-root",
            ...overrides,
          },
        ]}
      />,
    );

    const scoreCell = screen.getByTestId("eval-score-cell");
    expect(within(scoreCell).getByText("Skipped", { exact: true })).toBeVisible();
    expect(
      screen.getByText(`Skipped · ${WALK_SKIP_REASON}`),
    ).toBeVisible();
  });

  it("shows Skipped (no reason given) when skipped_reason and skip_reason are absent", () => {
    // Non-skip detail fields must not be treated as a skip reason.
    expect(
      evalSkipReason({
        skipped: true,
        status: "skipped",
        status_detail: "should not be used",
        reason: "should not be used",
        explanation: "should not be used",
        eval_explanation: "should not be used",
      }),
    ).toBeNull();
    expect(evalSkipText({ skipped: true, skip_reason: "   " })).toBe(
      "Skipped (no reason given)",
    );

    render(
      <EvalsTabView
        evals={[
          {
            id: "row-blank-skip",
            eval_name: "is_json-output.text",
            output_type: "Pass/Fail",
            status: "skipped",
            skipped: true,
            skipped_reason: null,
            skip_reason: "",
            status_detail: "unrelated status detail",
            score: null,
            result: null,
            spanId: "span-root",
          },
        ]}
      />,
    );

    expect(screen.getByText("Skipped (no reason given)")).toBeVisible();
    expect(
      screen.queryByText(/unrelated status detail/),
    ).not.toBeInTheDocument();
  });

  it("keeps evalStatusOf unchanged so skip_reason alone never overrides status", () => {
    expect(
      evalStatusOf({
        status: "completed",
        result: true,
        score: 100,
        skip_reason: "stale field",
      }),
    ).toBe("pass");
    expect(
      evalStatusOf({
        status: "skipped",
        skip_reason: WALK_SKIP_REASON,
      }),
    ).toBe("skipped");
  });

  it("shows skip_reason or Skipped (no reason given) in BreakdownRow", () => {
    const { rerender } = render(
      <BreakdownRow
        row={{
          span_id: "span-root",
          span_name: "traced_run",
          status: "skipped",
          skip_reason: WALK_SKIP_REASON,
        }}
      />,
    );
    expect(screen.getByText(WALK_SKIP_REASON)).toBeVisible();

    rerender(
      <BreakdownRow
        row={{
          span_id: "span-root",
          span_name: "traced_run",
          status: "skipped",
        }}
      />,
    );
    expect(screen.getByText("Skipped (no reason given)")).toBeVisible();
  });
});
