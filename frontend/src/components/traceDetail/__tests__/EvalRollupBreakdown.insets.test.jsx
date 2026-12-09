import { createTheme } from "@mui/material/styles";
import { expect, it } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import EvalRollupBreakdown from "../EvalRollupSection/EvalRollupBreakdown";

const rollup = {
  scope: "trace",
  evals: [
    {
      eval_config_id: "sample-check",
      eval_name: "Sample check",
      aggregate: { pass: 1, fail: 0 },
      spans: [
        {
          span_id: "sample-span",
          span_name: "Sample step",
          status: "completed",
          value: "pass",
        },
      ],
    },
  ],
};

it("keeps the expanded caption, search, and cards inside the drawer insets", () => {
  render(<EvalRollupBreakdown rollup={rollup} />, { theme: createTheme() });
  fireEvent.click(
    screen.getByRole("button", { name: /Show per-span breakdown/ }),
  );

  const content = screen.getByTestId("eval-rollup-caption").parentElement;
  expect(content).toContainElement(
    screen.getByRole("textbox", { name: "Search evaluations or spans" }),
  );
  expect(content).toContainElement(screen.getByText("Sample check"));
  expect(content).toHaveStyle({ paddingLeft: "12px", paddingRight: "12px" });
});
