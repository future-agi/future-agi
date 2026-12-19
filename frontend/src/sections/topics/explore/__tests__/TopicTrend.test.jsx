import React from "react";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it } from "vitest";
import { palette } from "src/theme/palette";
import TopicTrend from "../TopicTrend";
import { measureValues, releaseIndex } from "../topicTrendModel";

// The Table's Trend: the topic's measure a day over its last 14 days, with
// the release the topic is worse on as a dashed line on its day; sessions a
// day when the read did not draw the measure.

const theme = createTheme({ palette: palette("light") });
const show = (props) =>
  render(
    <ThemeProvider theme={theme}>
      <TopicTrend {...props} />
    </ThemeProvider>,
  );

const START = Date.parse("2026-12-06T00:00:00Z");
const dayText = (i) => new Date(START + i * 86400000).toISOString();

// Fourteen days from Dec 6, each `value(i)`.
const days = (value) =>
  Array.from({ length: 14 }, (_, i) => ({
    date: dayText(i).slice(0, 10),
    value: value(i),
  }));

// Refund status: sessions barely move while the measure drops after Dec 11.
const SESSIONS = days((i) => 1700 + i);
const MEASURE = days((i) => (i < 6 ? 0.92 : 0.61));
const RELEASE = { id: "r1", name: "Prompt v2.4", at: "2026-12-11T23:59:00Z" };

describe("the Table's Trend", () => {
  it("draws the measure a day, not sessions, when the read drew it", () => {
    show({ sparkline: SESSIONS, measure: MEASURE });
    const line = screen.getByTestId("topic-trend");
    expect(line).toHaveAttribute("data-measure", "true");
    expect(line).toHaveAttribute(
      "aria-label",
      expect.stringMatching(/^The measure a day, oldest first: 0\.92, 0\.92/),
    );
  });

  it("marks the release on its day, named in the line's words", () => {
    show({ sparkline: SESSIONS, measure: MEASURE, release: RELEASE });
    const marker = screen.getByTestId("topic-trend-release");
    // Dec 11 is the sixth of the fourteen days (0-based 5), of a 64 px line.
    expect(Number(marker.getAttribute("x1"))).toBeCloseTo((5 * 64) / 13, 5);
    expect(marker).toHaveTextContent("Prompt v2.4 · Dec 11");
    expect(screen.getByTestId("topic-trend")).toHaveAttribute(
      "aria-label",
      expect.stringMatching(/\. Prompt v2\.4 on Dec 11$/),
    );
  });

  it("draws no marker for a release outside the days drawn, or none", () => {
    const { unmount } = show({
      sparkline: SESSIONS,
      measure: MEASURE,
      release: { ...RELEASE, at: "2026-11-02T00:00:00Z" },
    });
    expect(screen.queryByTestId("topic-trend-release")).toBeNull();
    unmount();
    show({ sparkline: SESSIONS, measure: MEASURE });
    expect(screen.queryByTestId("topic-trend-release")).toBeNull();
  });

  it("breaks the line on a day with no reading", () => {
    const gap = MEASURE.map((p, i) => (i === 4 ? { ...p, value: null } : p));
    const { container } = show({ sparkline: SESSIONS, measure: gap });
    const d = container.querySelector("path").getAttribute("d");
    expect(d.match(/M/g)).toHaveLength(2);
    expect(screen.getByTestId("topic-trend")).toHaveAttribute(
      "aria-label",
      expect.stringContaining("0.92, no reading, 0.92"),
    );
  });

  it("keeps sessions a day when the read did not draw the measure", () => {
    show({ sparkline: SESSIONS.slice(0, 3), release: RELEASE });
    const line = screen.getByTestId("topic-trend");
    expect(line).not.toHaveAttribute("data-measure");
    expect(line).toHaveAttribute(
      "aria-label",
      "Sessions a day, oldest first: 1700, 1701, 1702",
    );
  });
});

describe("the Trend's readers", () => {
  it("needs two days with a reading to draw the measure", () => {
    expect(measureValues([], SESSIONS)).toBeNull();
    expect(measureValues(MEASURE.slice(0, 1), SESSIONS)).toBeNull();
    expect(measureValues(MEASURE, SESSIONS).values).toHaveLength(14);
  });

  it("finds the release's day among the days drawn", () => {
    const { days: drawn } = measureValues(MEASURE, SESSIONS);
    expect(releaseIndex(RELEASE, drawn)).toBe(5);
    expect(releaseIndex({ name: "x", at: "nope" }, drawn)).toBe(-1);
    expect(releaseIndex(null, drawn)).toBe(-1);
  });
});
