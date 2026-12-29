// The compare Data tab rounds amounts and latency the way the Matrix does
// (`$0.0013`, never `$0.00133333333333`) and names evaluators in words.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import { OpsCell } from "../MetricCells";
import { RowCell } from "../ExampleCells";
import { TrialDots } from "../OutputCell";

afterEach(cleanup);

const runsById = {
  b: { run_id: "b", label: "#3" },
  c: { run_id: "c", label: "#4" },
};
const defsByKey = {
  "ops:cost": {
    key: "ops:cost",
    name: "Cost",
    kind: "system",
    output_type: "usd",
  },
  "ops:latency": {
    key: "ops:latency",
    name: "Latency",
    kind: "system",
    output_type: "ms",
  },
  "m-correct": {
    key: "m-correct",
    name: "answer_correctness",
    kind: "eval",
    output_type: "pass_fail",
  },
};
const context = { runsById, defsByKey, baselineId: "b" };

describe("compare Data cells", () => {
  it("rounds a run's spend to 2 significant figures", () => {
    const data = {
      example_id: "e1",
      results: {
        b: { status: "completed", cost: 0.0012 },
        c: { status: "completed", cost: 0.00133333333333 },
      },
    };
    render(
      <OpsCell data={data} context={context} runId="c" metricKey="ops:cost" />,
    );
    expect(screen.getByText("$0.0013")).toBeInTheDocument();
    expect(screen.queryByText(/0\.00133/)).not.toBeInTheDocument();
  });

  it("rounds the baseline's own spend too", () => {
    const data = {
      example_id: "e1",
      results: { b: { status: "completed", cost: 0.0013333333333 } },
    };
    render(
      <OpsCell data={data} context={context} runId="b" metricKey="ops:cost" />,
    );
    expect(screen.getByText("$0.0013")).toBeInTheDocument();
  });

  it("reads latency as whole ms under a second and 1 decimal above", () => {
    const data = {
      example_id: "e1",
      results: {
        b: { status: "completed", latency_ms: 914.4 },
        c: { status: "completed", latency_ms: 1234 },
      },
    };
    render(
      <>
        <OpsCell
          data={data}
          context={context}
          runId="b"
          metricKey="ops:latency"
        />
        <OpsCell
          data={data}
          context={context}
          runId="c"
          metricKey="ops:latency"
        />
      </>,
    );
    expect(screen.getByText("914 ms")).toBeInTheDocument();
    expect(screen.getByText("1.2 s")).toBeInTheDocument();
  });

  it("names the evaluator a row got worse on in words", () => {
    const data = {
      example_id: "e1",
      row_order: 2,
      results: {
        b: { status: "completed" },
        c: { status: "completed", movement: { "m-correct": "regressed" } },
      },
    };
    render(<RowCell data={data} context={context} />);
    expect(screen.getByTestId("row-worse-evals")).toHaveTextContent(
      "Answer correctness ↓",
    );
    expect(screen.queryByText(/answer_correctness/)).not.toBeInTheDocument();
  });

  it("names the evaluator in the trial dots' label in words", () => {
    render(
      <TrialDots
        outcome={{ n: 1, tone: "pass", label: "Pass", dots: [true] }}
        metricName="answer_correctness"
      />,
    );
    expect(screen.getByLabelText("Pass on Answer correctness")).toBeTruthy();
    expect(screen.queryByLabelText(/answer_correctness/)).toBeNull();
  });
});
