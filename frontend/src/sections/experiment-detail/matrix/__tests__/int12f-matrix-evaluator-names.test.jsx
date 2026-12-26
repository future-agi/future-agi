import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import MatrixCell from "../MatrixCell";
import MatrixHoverCard from "../MatrixHoverCard";
import { metricDefsOf, metricNamesOf } from "../matrixModel";

vi.mock("src/components/iconify", () => ({ default: () => null }));

afterEach(cleanup);

const metric = {
  key: "eval:shared-policy",
  name: "answer_correctness",
  display_name: "Policy accuracy",
  local_metric_ids: { candidate: "policy-candidate" },
};
const matrix = { summary: { metrics: [metric] } };
const props = {
  runLabel: "#4",
  metricNames: metricNamesOf(matrix),
  metricDefs: metricDefsOf(matrix),
};
const row = { row_id: "row-1", label: "1", title: "Example" };

function showCell(cell) {
  const view = render(
    <MatrixCell {...props} cell={cell} rowLabel={row.label} dense />,
  );
  const anchor = screen.getByRole("gridcell");
  view.rerender(
    <>
      <MatrixCell {...props} cell={cell} rowLabel={row.label} dense />
      <MatrixHoverCard
        {...props}
        open
        anchorEl={anchor}
        row={row}
        cell={cell}
      />
    </>,
  );
  return anchor;
}

it.each([metric.name, metric.key, "eval:policy-candidate"])(
  "uses the saved evaluator name in both hover surfaces for %s",
  async (key) => {
    const anchor = showCell({ trials: [false], failed_evals: [[key]] });
    fireEvent.mouseOver(anchor.querySelector('[data-trial="fail"]'));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Policy accuracy ✕",
    );
    expect(
      within(screen.getByRole("dialog")).getByText("Policy accuracy ✕"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/^answer_correctness/)).not.toBeInTheDocument();
  },
);

it("names a score-only evaluator in its cell and hover card", () => {
  const anchor = showCell({
    trials: [null],
    scores: { [metric.key]: { status: "assessed", value: 3 } },
  });
  expect(anchor).toHaveAccessibleName("#4 1: Policy accuracy 3");
  expect(screen.getByRole("dialog")).toHaveTextContent("Policy accuracy 3");
});
