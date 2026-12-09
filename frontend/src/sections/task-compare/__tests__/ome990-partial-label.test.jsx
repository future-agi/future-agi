import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen } from "@testing-library/react";
import { palette } from "src/theme/palette";
import { expect, it } from "vitest";
import LaneHeader from "../LaneHeader";
import { laneVerdict, pipTooltip } from "../workspaceModel";

const theme = createTheme({ palette: palette("light") });
const unscoredCheck = { key: "relevance", passed: null };
const passing = {
  trial: 1,
  outcome: "pass",
  partial: true,
  scored_checks: 1,
  unscored_checks: 1,
  checks: [{ key: "has_answer", passed: true }, unscoredCheck],
};
const failing = {
  ...passing,
  outcome: "fail",
  scored_checks: 2,
  checks: [...passing.checks, { key: "has_citation", passed: false }],
};
const carried = {
  ...passing,
  outcome: "carried",
  carried_outcome: "pass",
  carried_from: "#1A",
};
const unscored = { trial: 1, outcome: "unknown", checks: [unscoredCheck] };
const fullyScored = { trial: 1, outcome: "pass", checks: [passing.checks[0]] };

it.each([
  ["partial pass", passing, "pass", "Passed 1/1 · 1 of 2 checks scored"],
  ["partial fail", failing, "fail", "Failed 0/1 · 2 of 3 checks scored"],
  [
    "partial carried result",
    carried,
    "pass",
    "Passed 1/1 · 1 of 2 checks scored · carried from #1A",
  ],
  ["unscored result", unscored, "unscored", "Ran · not scored"],
  ["fully scored result", fullyScored, "pass", "Passed 1/1", "1/1"],
])("shows the lane verdict for %s", (_, trial, key, label, visible = label) => {
  const lane = {
    run_id: "run-1",
    label: "#2A",
    name: "Parcel helper",
    kind: "execution",
    ran_row: true,
    trials: [trial],
  };
  const verdict = laneVerdict(lane);
  expect(verdict).toMatchObject({ key, label });
  render(
    <ThemeProvider theme={theme}>
      <LaneHeader lane={{ ...lane, verdict }} trial={trial} actions={[]} />
    </ThemeProvider>,
  );
  expect(screen.getByText(visible)).toBeVisible();
});

it.each([
  ["partial pass", passing, "Trial 1 · passed · 1 of 2 checks scored"],
  [
    "partial fail",
    failing,
    "Trial 1 · failed · 2 of 3 checks scored · has_citation ✕",
  ],
  [
    "partial carried result",
    carried,
    "Trial 1 · carried, not rerun · 1 of 2 checks scored",
  ],
  ["unscored result", unscored, "Trial 1 · ran · not scored"],
  ["fully scored result", fullyScored, "Trial 1 · passed"],
])("describes the trial pip for %s", (_, trial, label) => {
  expect(pipTooltip(trial)).toBe(label);
});
