import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import MatrixHoverCard from "src/sections/experiment-detail/matrix/MatrixHoverCard";
import { palette } from "src/theme/palette";

const ID = "dc578955-a70e-4ab3-893a-8451522e565f";
const theme = createTheme({ palette: palette("light") });
const anchor = document.createElement("div");
document.body.appendChild(anchor);

const show = (metricNames, failed) =>
  render(
    <ThemeProvider theme={theme}>
      <MatrixHoverCard
        anchorEl={anchor}
        open
        row={{ row_id: "row-1", label: "1", title: "Check an invoice" }}
        runLabel="#2"
        cell={{ pass: 0, fail: 1, scored: 1, failed_evals: [[failed]] }}
        metricNames={metricNames}
        onOpenTrajectory={() => {}}
      />
    </ThemeProvider>,
  );

afterEach(cleanup);

it("names the failed check by its evaluation name, not its id", () => {
  show({ [ID]: "Correct invoice action" }, ID);
  expect(screen.getByText("Correct invoice action ✕")).toBeInTheDocument();
  expect(document.body.textContent).not.toMatch(/dc578955/i);
});

it("names a prefixed failed check key by its evaluation name", () => {
  show({ [ID]: "Correct invoice action" }, `eval:${ID}`);
  expect(screen.getByText("Correct invoice action ✕")).toBeInTheDocument();
});

it("never shows a raw id when the failed check has no known name", () => {
  show({}, ID);
  expect(document.body.textContent).not.toMatch(/dc578955/i);
  expect(screen.getByText("A check failed ✕")).toBeInTheDocument();
});

it("keeps the readable label for a named eval key", () => {
  show({}, "eval:voice_task_completion");
  expect(screen.getByText("Voice task completion ✕")).toBeInTheDocument();
});
