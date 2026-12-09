import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";

import BreakdownRow from "../EvalRollupSection/BreakdownRow";
import EvalRollupBreakdown from "../EvalRollupSection/EvalRollupBreakdown";
import { SpanInViewContext } from "../EvalRollupSection/spanInViewContext";

const rows = [
  {
    span_id: "s1",
    span_name: "root",
    status: "completed",
    value: "fail",
    explanation: "The answer omits the required source.",
  },
  {
    span_id: "s2",
    span_name: "child call",
    status: "completed",
    value: "pass",
  },
];

const rollup = {
  scope: "span",
  evals: [
    {
      eval_config_id: "cfg-1",
      eval_name: "Judge",
      target_type: "span",
      aggregate: { pass: 1, fail: 1 },
      spans: rows,
    },
  ],
};

const viewSpan = { name: "View span", exact: true };

const breakdown = (spanInView, onSelectSpan) => (
  <SpanInViewContext.Provider value={spanInView}>
    <EvalRollupBreakdown rollup={rollup} onSelectSpan={onSelectSpan} />
  </SpanInViewContext.Provider>
);

const openBreakdown = (user) =>
  user.click(
    screen.getByRole("button", { name: "Show how 1 of 2 passed is counted" }),
  );

describe("View span in the Evals breakdown", () => {
  it("offers navigation only on rows not already in view", async () => {
    const user = userEvent.setup();
    const onSelectSpan = vi.fn();
    const { rerender } = render(breakdown("s1", onSelectSpan));
    await openBreakdown(user);

    // The current span's row and verdict stay visible.
    expect(screen.getByText("root", { exact: true })).toBeVisible();
    expect(screen.getByText("Fail", { exact: true })).toBeVisible();
    await user.click(screen.getByRole("button", viewSpan));
    expect(onSelectSpan).toHaveBeenCalledExactlyOnceWith("s2");

    rerender(breakdown("s2", onSelectSpan));
    await user.click(screen.getByRole("button", viewSpan));
    expect(onSelectSpan.mock.calls).toEqual([["s2"], ["s1"]]);
  });

  it("explains the latest result on the open span without offering a jump to itself", async () => {
    const user = userEvent.setup();
    const latestResult = {
      scope: "span",
      evals: [
        {
          ...rollup.evals[0],
          aggregate: { pass: 0, fail: 1 },
          spans: [rows[0]],
        },
      ],
    };
    render(
      <SpanInViewContext.Provider value="s1">
        <EvalRollupBreakdown rollup={latestResult} onSelectSpan={vi.fn()} />
      </SpanInViewContext.Provider>,
    );

    await user.click(
      screen.getByRole("button", { name: "Show how 0 of 1 passed is counted" }),
    );
    expect(screen.getByText("0 of 1 passed", { exact: true })).toBeVisible();
    expect(screen.getByText("Fail", { exact: true })).toBeVisible();
    expect(screen.queryByRole("button", viewSpan)).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Show explanation" }));
    expect(screen.getByText(rows[0].explanation)).toBeVisible();
    await user.click(
      screen.getByRole("button", { name: "Hide how 0 of 1 passed is counted" }),
    );
    expect(
      await screen.findByRole("button", {
        name: "Show how 0 of 1 passed is counted",
      }),
    ).toHaveAttribute("aria-expanded", "false");
  });

  it("keeps navigation on every row when no span is identified", async () => {
    const user = userEvent.setup();
    render(breakdown(null, vi.fn()));
    await openBreakdown(user);

    expect(screen.getAllByRole("button", viewSpan)).toHaveLength(2);
  });

  it("keeps navigation on a standalone row without a provider", () => {
    render(<BreakdownRow row={rows[0]} onSelectSpan={vi.fn()} />);

    expect(screen.getByRole("button", viewSpan)).toBeEnabled();
  });
});
