/* eslint-disable react/prop-types */
// Token, message and price limits per row are accepted like the time limit:
// a valid value raises no issue on the card or the Configuration step, and
// its help says how the server applies it. The time limit's help says a row
// stops after the call in flight ends once the limit has passed, and that a
// prompt row whose model call fails is not run again while a time limit is
// set.
import React from "react";
import { describe, expect, it } from "vitest";
import { useForm } from "react-hook-form";
import { render, screen } from "src/utils/test-utils";
import RowLimits from "../RowLimits";
import * as rowLimitsModel from "../rowLimitsModel";
import { configurationIssues } from "src/sections/develop-detail/Experiment/stepIssues";

const {
  ROW_LIMIT_HELP,
  TIME_LIMIT_HELP,
  TIME_LIMIT_NO_RETRY,
  rowLimitStepIssues,
} = rowLimitsModel;

function Card({ limits }) {
  const form = useForm({
    defaultValues: { promptConfig: [{ rowLimits: limits }] },
  });
  return <RowLimits control={form.control} fieldPrefix="promptConfig.0" />;
}

const run = (rowLimits) => ({
  name: "Limits",
  experimentType: "llm",
  promptConfig: [
    {
      targetType: "prompt",
      name: "support",
      promptId: "1b2c3d4e-0000-4000-8000-000000000001",
      promptVersion: "1b2c3d4e-0000-4000-8000-000000000002",
      model: [{ value: "gpt-4o-mini" }],
      rowLimits,
    },
  ],
});

describe("per-row token, message and price limits", () => {
  it("keeps no refusal list or line", () => {
    expect(rowLimitsModel).not.toHaveProperty("UNAVAILABLE_ROW_LIMITS");
    expect(rowLimitsModel).not.toHaveProperty("UNAVAILABLE_ROW_LIMITS_TEXT");
    expect(rowLimitsModel).not.toHaveProperty("unavailableRowLimitsText");
  });

  it("says how the server applies them", () => {
    expect(ROW_LIMIT_HELP).toBe(
      "Token and price limits cap each model call's reply to what is left for the row; a row that goes over a limit stops with an error naming the limit. The message limit counts the messages sent on each model call; a call that would pass it is not sent.",
    );
    expect(ROW_LIMIT_HELP).not.toMatch(/release/i);
  });

  it.each([{ tokens: 500 }, { messages: 2 }, { cost_usd: 0.05 }])(
    "accepts %j with no issue and shows its help",
    (limits) => {
      render(<Card limits={limits} />);
      const [key] = Object.keys(limits);
      expect(screen.getByTestId(`row-limit-${key}`)).toBeInTheDocument();
      expect(screen.queryByTestId("row-limits-issues")).not.toBeInTheDocument();
      expect(screen.getByTestId("row-limits-help")).toHaveTextContent(
        ROW_LIMIT_HELP,
      );
      expect(screen.queryByText(/available in this release/)).toBeNull();
      // No time limit: no time help and no no-retry line.
      expect(
        screen.queryByTestId("row-limits-time-help"),
      ).not.toBeInTheDocument();
      expect(rowLimitStepIssues({ rowLimits: limits })).toEqual([]);
      const issues = configurationIssues(run(limits));
      expect(issues.filter((text) => /limit/i.test(text))).toEqual([]);
    },
  );

  it("accepts all four limits together and shows both helps", () => {
    const limits = { tokens: 500, messages: 2, cost_usd: 0.05, timeout_s: 30 };
    render(<Card limits={limits} />);
    expect(screen.queryByTestId("row-limits-issues")).not.toBeInTheDocument();
    expect(screen.getByTestId("row-limits-help")).toBeInTheDocument();
    expect(screen.getByTestId("row-limits-time-help")).toBeInTheDocument();
    expect(rowLimitStepIssues({ rowLimits: limits })).toEqual([]);
  });

  it("still reports a token limit that is not a whole number", () => {
    expect(rowLimitStepIssues({ rowLimits: { tokens: "12.5" } })).toEqual([
      "Limits per row: Tokens must be a whole number",
    ]);
  });

  it("runs with a time limit alone and says when it stops a row", () => {
    render(<Card limits={{ timeout_s: 30 }} />);
    expect(screen.queryByTestId("row-limits-issues")).not.toBeInTheDocument();
    expect(screen.queryByTestId("row-limits-help")).not.toBeInTheDocument();
    expect(screen.getByTestId("row-limits-time-help")).toHaveTextContent(
      TIME_LIMIT_HELP,
    );
    expect(TIME_LIMIT_HELP).toMatch(/after the call in flight ends/);
    expect(TIME_LIMIT_HELP).toMatch(/before and after each model call/);
    // A failed model call is not run again while a time limit is set.
    expect(screen.getByTestId("row-limits-time-help")).toHaveTextContent(
      TIME_LIMIT_NO_RETRY,
    );
    expect(TIME_LIMIT_NO_RETRY).toBe(
      "In a prompt run with a time limit, a row whose model call fails is not run again, even after a temporary failure such as a rate limit.",
    );
    expect(rowLimitStepIssues({ rowLimits: { timeout_s: 30 } })).toEqual([]);
  });
});
