// A count of zero is not a chip: a run with no steps does not read
// "0 steps · 0 tool calls".
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render } from "@testing-library/react";
import { StepsCell } from "../cells/MetricCells";
import { stepsLine, totalsText } from "../drawer/alignSteps";

afterEach(cleanup);

describe("zero step counts", () => {
  it("leaves the steps chip out of the totals when there are none", () => {
    const text = totalsText({
      steps: 0,
      llmCalls: 0,
      toolCalls: 0,
      toolErrors: 0,
      ms: 900,
    });
    expect(text).not.toMatch(/0 steps|0 tool calls/);
  });

  it("has no steps line for a run with no steps", () => {
    expect(stepsLine({ steps: 0, tool_calls: 0, tool_errors: 0 })).toBeNull();
    expect(stepsLine({ steps: 3, tool_calls: 1, tool_errors: 0 })).toBe(
      "3 steps · 1 tool call",
    );
  });

  it("shows no 0 steps chip in the steps cell", () => {
    const { container } = render(
      <StepsCell
        runId="r"
        context={{}}
        data={{ results: { r: { steps: { steps: 0, tool_calls: 0 } } } }}
      />,
    );
    expect(container.textContent).not.toMatch(/0 steps/);
  });
});
