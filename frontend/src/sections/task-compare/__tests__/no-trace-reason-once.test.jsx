import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";
import { describe, expect, it, vi } from "vitest";
import LaneHeader from "../LaneHeader";
import { whyLine } from "../storyGrid";

const DEFAULT_REASON = "No trace was recorded for this trial";

function mountHeader({ reason, layout } = {}) {
  const trial = { trial: 1, outcome: "unknown", steps: [], story: [] };
  const lane = {
    id: "run-1",
    label: "Run 1",
    kind: "sdk",
    color: { solid: "#3366ff" },
    verdict: { key: "none", tone: "none", label: "Ran · not scored" },
    trials: [trial],
    noTrace: true,
    noTraceReason: reason,
  };
  const noop = vi.fn();
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <MemoryRouter>
        <LaneHeader
          lane={lane}
          trial={trial}
          isBaseline
          onFocus={noop}
          onTrial={noop}
          onStepTrial={noop}
          fmt="abs"
          onFmt={noop}
          onDelta={noop}
          actions={[]}
          allTrials={[trial]}
          layout={layout}
        />
      </MemoryRouter>
    </ThemeProvider>,
  );
}

describe("Side by side lane header without a trace", () => {
  it.each([
    ["desktop", undefined],
    ["phone", "phone"],
  ])("says the default no-trace reason once on %s", (_, layout) => {
    mountHeader({ reason: DEFAULT_REASON, layout });
    expect(screen.getByText(DEFAULT_REASON)).toBeInTheDocument();
    expect(screen.queryByText(/No trace · No trace/)).toBeNull();
  });

  it.each([
    ["desktop", undefined],
    ["phone", "phone"],
  ])(
    "keeps the No trace label before a reason that does not say it on %s",
    (_, layout) => {
      const reason = "An upstream span was excluded by the export policy.";
      mountHeader({ reason, layout });
      expect(screen.getByText(`No trace · ${reason}`)).toBeInTheDocument();
    },
  );
});

describe("Side by side why line when no steps were recorded", () => {
  const names = new Map([
    ["a", "Run A"],
    ["b", "Run B"],
  ]);
  const passed = { scored: 1, pass: 1 };

  it("does not claim the same number of steps when no lane took a step", () => {
    const text = whyLine({
      grid: { beatCount: [0, 0] },
      rows: [],
      lanes: [
        { id: "a", verdict: passed, steps: [] },
        { id: "b", verdict: passed, steps: [] },
      ],
      names,
    });
    expect(text).toBe("Every run passed.");
    expect(text).not.toMatch(/steps/);
  });

  it("still says the same number of steps when every lane took steps", () => {
    const text = whyLine({
      grid: { beatCount: [2, 2] },
      rows: [],
      lanes: [
        { id: "a", verdict: passed, steps: [{ n: 1 }, { n: 2 }] },
        { id: "b", verdict: passed, steps: [{ n: 1 }, { n: 2 }] },
      ],
      names,
    });
    expect(text).toBe("Every run passed, in the same number of steps.");
  });
});
