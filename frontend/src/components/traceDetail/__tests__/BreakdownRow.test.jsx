import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";

import BreakdownRow from "../EvalRollupSection/BreakdownRow";
import EvalRollupBreakdown from "../EvalRollupSection/EvalRollupBreakdown";

const row = { span_id: "span-1", span_name: "LLM call" };

describe("eval breakdown rows", () => {
  it.each([
    ["pass", "Pass"],
    ["fail", "Fail"],
    [0, "0"],
    [72, "72"],
    [["safe", "helpful"], "safe, helpful"],
  ])(
    "shows the completed result %j rather than its lifecycle status",
    (value, text) => {
      render(<BreakdownRow row={{ ...row, status: "completed", value }} />);
      expect(screen.getByText(text, { exact: true })).toBeVisible();
      expect(
        screen.queryByText("completed", { exact: true }),
      ).not.toBeInTheDocument();
    },
  );

  it("shows one exact Fail and no lowercase fail in the breakdown scope", async () => {
    const user = userEvent.setup();
    render(
      <>
        <EvalRollupBreakdown
          rollup={{
            scope: "trace",
            evals: [
              {
                eval_config_id: "cfg-1",
                eval_name: "Judge",
                target_type: "span",
                aggregate: { fail: 1, pass: 1 },
                spans: [
                  { ...row, status: "completed", value: "fail" },
                  {
                    span_id: "span-2",
                    span_name: "Another call",
                    status: "completed",
                    value: "pass",
                  },
                ],
              },
            ],
          }}
        />
        <span>Fail</span>
      </>,
    );
    const toggle = screen.getByRole("button", {
      name: "Show per-span breakdown · 1 eval across 2 spans",
    });
    await user.click(toggle);

    const breakdown = within(toggle.parentElement);
    expect(breakdown.queryAllByText("Fail", { exact: true })).toHaveLength(1);
    expect(breakdown.queryAllByText("fail", { exact: true })).toHaveLength(0);
    expect(breakdown.getByText("Pass", { exact: true })).toBeVisible();
  });

  it.each(["pending", "running"])(
    "shows %s instead of a stale result",
    (status) => {
      render(<BreakdownRow row={{ ...row, status, value: "pass" }} />);
      expect(screen.getByText(status, { exact: true })).toBeVisible();
      expect(screen.queryByText(/^pass$/i)).not.toBeInTheDocument();
    },
  );

  it("shows an execution error instead of a stale result", () => {
    render(<BreakdownRow row={{ ...row, status: "errored", value: "pass" }} />);
    expect(screen.getByText("Error", { exact: true })).toBeVisible();
    expect(screen.queryByText(/^pass$/i)).not.toBeInTheDocument();
  });

  it("shows the skip reason and keeps unavailable navigation disabled", () => {
    render(
      <BreakdownRow
        row={{ ...row, status: "skipped", skipped_reason: "Budget exhausted" }}
      />,
    );
    expect(screen.getByText("Budget exhausted")).toBeVisible();
    expect(screen.getByRole("button", { name: "View span" })).toBeDisabled();
  });

  it("navigates to the selected span and expands its explanation", async () => {
    const onSelectSpan = vi.fn();
    const user = userEvent.setup();
    render(
      <BreakdownRow
        row={{
          ...row,
          status: "completed",
          value: "fail",
          explanation: "An unsupported claim.",
        }}
        onSelectSpan={onSelectSpan}
      />,
    );
    await user.click(screen.getByRole("button", { name: "View span" }));
    expect(onSelectSpan).toHaveBeenCalledExactlyOnceWith("span-1");
    await user.click(screen.getByRole("button", { name: "Show explanation" }));
    expect(screen.getByText("An unsupported claim.")).toBeVisible();
  });
});
