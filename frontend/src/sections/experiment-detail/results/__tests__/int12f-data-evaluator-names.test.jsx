import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import OutputCell from "../cells/OutputCell";
import ResultGroupHeader from "../headers/ResultGroupHeader";
import { buildResultColumns, resultsColumnCatalog } from "../resultsColumns";

vi.mock("src/components/iconify", () => ({ default: () => null }));

afterEach(cleanup);

const metric = {
  key: "eval:shared-policy",
  name: "answer_correctness",
  display_name: "Policy accuracy",
  output_type: "pass_fail",
};
const runsById = {
  b: { run_id: "b", label: "#3" },
  c: { run_id: "c", label: "#4" },
};
const summary = { runs: Object.values(runsById), metrics: [metric] };

it("shows the saved evaluator name in the Data header, hover and column controls", async () => {
  const group = buildResultColumns({ summary, runsById, baselineId: "b" }).find(
    (col) => col.groupId === metric.key,
  );
  render(
    <ResultGroupHeader group={group.headerGroupComponentParams.resultGroup} />,
  );
  fireEvent.mouseOver(screen.getByText("Policy accuracy"));
  expect(await screen.findByRole("tooltip")).toHaveTextContent(
    "Policy accuracy",
  );
  expect(screen.queryByText(/answer_correctness/)).not.toBeInTheDocument();
  expect(group.children.map((child) => child.headerName)).toEqual([
    "Policy accuracy #3",
    "Policy accuracy #4",
  ]);
  expect(
    resultsColumnCatalog(summary).find((col) => col.id === metric.key).label,
  ).toBe("Policy accuracy");
});

it("names the evaluator in the Data output cell's trial hover", async () => {
  render(
    <OutputCell
      data={{
        example_id: "r1",
        results: {
          c: {
            status: "completed",
            output: "Example answer",
            scores: { [metric.key]: { value: 1 } },
          },
        },
      }}
      context={{
        runsById,
        primaryMetricKey: metric.key,
        defsByKey: { [metric.key]: metric },
      }}
      runId="c"
    />,
  );
  fireEvent.mouseOver(screen.getByLabelText("Pass on Policy accuracy"));
  expect(await screen.findByRole("tooltip")).toHaveTextContent(
    "Pass on Policy accuracy",
  );
  expect(screen.queryByLabelText(/answer_correctness/)).not.toBeInTheDocument();
});
