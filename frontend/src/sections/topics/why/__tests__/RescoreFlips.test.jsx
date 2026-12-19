import React from "react";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import BehaviourSection from "../BehaviourSection";
import { rescoreFlipsOf } from "../whyBehaviour";

vi.mock("src/components/iconify", () => ({ default: () => null }));

// When the eval changed how the number is measured, its re-score scored the
// same runs with both versions: the flip bar counts the runs only the new
// version fails ("300 runs re-scored with both versions · 36 worse").

const theme = createTheme({ palette: palette("light") });
const RESULT = { verdict: { kind: "eval_changed" }, family: "measurement" };
const FLIPS = {
  worse: 36,
  better: 0,
  same: 264,
  matched_on: "the same sessions, scored by both versions",
};
const rescored = (status = "completed", flips = FLIPS) => ({
  result: RESULT,
  rescore: { status, flips },
});

describe("rescoreFlipsOf", () => {
  it("reads a finished re-score's flips when the eval changed", () => {
    expect(rescoreFlipsOf(RESULT, rescored())).toEqual({
      pairs: 300,
      worse: 36,
      better: 0,
      same: 264,
      matchedOn: "the same sessions, scored by both versions",
    });
  });

  it("has none until the re-score is done, or for a score", () => {
    expect(rescoreFlipsOf(RESULT, rescored("running"))).toBeNull();
    expect(rescoreFlipsOf(RESULT, rescored("completed", null))).toBeNull();
    expect(rescoreFlipsOf(RESULT, { result: RESULT })).toBeNull();
  });

  it("has none for any other verdict", () => {
    const cause = { verdict: { kind: "cause" }, family: "measurement" };
    expect(rescoreFlipsOf(cause, rescored())).toBeNull();
    const agent = { verdict: { kind: "eval_changed" }, family: "agent" };
    expect(rescoreFlipsOf(agent, rescored())).toBeNull();
  });
});

describe("The re-scored eval's flip bar", () => {
  const renderSection = (explanation) =>
    render(
      <ThemeProvider theme={theme}>
        <BehaviourSection result={RESULT} explanation={explanation} />
      </ThemeProvider>,
    );

  it("counts the runs only the new version fails", () => {
    renderSection(rescored());
    expect(
      screen.getByText("What the new eval does differently"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("why-flip-bar")).toHaveTextContent(
      "300 runs re-scored with both versions",
    );
    expect(screen.getByTestId("why-flip-worse")).toHaveTextContent("36 worse");
    expect(screen.getByTestId("why-flip-same")).toHaveTextContent("264 same");
    expect(screen.queryByTestId("why-flip-better")).toBeNull();
  });

  it("draws nothing while the re-score runs", () => {
    renderSection(rescored("running"));
    expect(screen.queryByTestId("why-behaviour")).toBeNull();
  });
});
