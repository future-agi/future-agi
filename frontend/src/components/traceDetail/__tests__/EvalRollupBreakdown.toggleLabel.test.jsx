import { expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import EvalRollupBreakdown from "../EvalRollupSection/EvalRollupBreakdown";

const makeRollup = (spanIdsByEval) => ({
  scope: "trace",
  evals: spanIdsByEval.map((spanIds, index) => ({
    eval_config_id: `config-${index}`,
    eval_name: `Check ${index}`,
    aggregate: { pass: spanIds.length, fail: 0 },
    spans: spanIds.map((id) => ({
      span_id: id,
      span_name: "Lookup step",
      status: "completed",
      value: "pass",
    })),
  })),
});

it.each([
  [[["a"]], "1 eval on 1 span"],
  [[["a", "b"]], "1 eval across 2 spans"],
  [
    [
      ["a", "b"],
      ["b", "c"],
    ],
    "2 evals across 3 spans",
  ],
])("shows the distinct span and eval counts for %j as %s", (spanIds, label) => {
  render(<EvalRollupBreakdown rollup={makeRollup(spanIds)} />);

  const toggle = screen.getByRole("button", {
    name: `Show per-span breakdown · ${label}`,
  });
  expect(toggle).toBeVisible();
  expect(toggle).toHaveAttribute("aria-expanded", "false");
});

it("leaves spans whose result is still pending out of the span count", () => {
  const rollup = makeRollup([["a", "b"]]);
  rollup.evals[0].aggregate = { pass: 1, fail: 0 };
  rollup.evals[0].spans[1] = {
    ...rollup.evals[0].spans[1],
    status: "pending",
    value: null,
  };
  render(<EvalRollupBreakdown rollup={rollup} />);

  expect(
    screen.getByRole("button", {
      name: "Show per-span breakdown · 1 eval on 1 span",
    }),
  ).toBeVisible();
});
