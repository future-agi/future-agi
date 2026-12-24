import React from "react";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import BehaviourSection from "../BehaviourSection";
import { oddsTiles } from "../whyApi";
import { flipHeading, rescoreFlipsOf } from "../whyBehaviour";
import { signOdds } from "../whyRescore";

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

  it("carries the re-score's word for what it scored and both versions", () => {
    const named = {
      result: RESULT,
      rescore: {
        status: "completed",
        flips: FLIPS,
        unit: "traces",
        old: { label: "Tone v3" },
        new: { label: "Tone v4" },
      },
    };
    const flips = rescoreFlipsOf(RESULT, named);
    expect(flips).toMatchObject({ noun: "traces", versions: ["v3", "v4"] });
    // The design's heading names the versions, in the tile's own noun.
    expect(flipHeading(flips, true)).toBe("300 traces re-scored · v3 vs v4");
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

describe("The re-score's sign test", () => {
  const ODDS = { p: 2.9e-11, bucket: "< 1 in 10,000", range: 3.677 };
  const RESCORE = { unit: "sessions", flips: FLIPS, odds: ODDS };

  it("names the runs that flipped each way", () => {
    expect(signOdds(RESCORE, "Tone v4")).toEqual({
      p: 2.9e-11,
      bucket: "< 1 in 10,000",
      range: 3.677,
      method: "sign",
      tip: "Sign test: 36 re-scored sessions got worse under Tone v4, 0 better.",
    });
    expect(signOdds({ ...RESCORE, odds: null }, "Tone v4")).toBeNull();
    expect(signOdds({ ...RESCORE, flips: null }, "Tone v4")).toBeNull();
  });

  it("fills the how-sure tiles with the sign test", () => {
    const result = {
      ...RESULT,
      series: { unit: "%" },
      odds: signOdds(RESCORE, "Tone v4"),
    };
    const [noise, range] = oddsTiles(result);
    expect(noise).toMatchObject({
      value: "< 1 in 10,000",
      label: "Chance of noise",
      tooltip:
        "Sign test: 36 re-scored sessions got worse under Tone v4, 0 better.",
    });
    expect(range.value).toBe("±3.7 points");
    expect(range.tooltip).toMatch(/^Share of re-scored runs that got worse/);
  });
});
