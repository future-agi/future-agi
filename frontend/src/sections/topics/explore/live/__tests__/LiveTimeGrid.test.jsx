import React from "react";
import { render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

// The changes marked as expected the grid reads: none unless a test sets
// them; what it asked for is kept.
const marks = vi.hoisted(() => ({ list: [], asked: [] }));
vi.mock("src/sections/topics/why/releaseMarkers", async (importOriginal) => ({
  ...(await importOriginal()),
  useExpectedMarks: (projectId, window, options) => {
    marks.asked.push({ projectId, window, options });
    return marks.list;
  },
}));

import LiveTimeGrid from "../LiveTimeGrid";

// Over time: a card draws the release its topic is clearly worse on, and
// says when that change was marked as expected, as the topic chart does.

const theme = createTheme({ palette: palette("light"), typography });
const DAYS = Array.from(
  { length: 14 },
  (_, i) => `2026-12-${String(i + 5).padStart(2, "0")}`,
);
const MEASURE = {
  id: "resolution_rate",
  label: "Resolution rate",
  unit: "pct",
  higher_is_better: true,
};
const refund = (release) => ({
  id: "refund",
  name: "Refund status",
  sessions: 24254,
  chips: [],
  measure: { value: 0.61, delta: -0.31, previous: 0.92 },
  trend: DAYS.map((date) => ({ date, value: 1700 })),
  measure_daily: DAYS.map((date, i) => ({ date, value: i < 7 ? 0.92 : 0.6 })),
  release,
});
const PROMPT = {
  id: "r1",
  name: "Prompt v2.4",
  at: "2026-12-11T23:59:00Z",
};

const renderGrid = (topics) =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter>
        <LiveTimeGrid
          projectId="p1"
          topics={topics}
          measure={MEASURE}
          topicPath={(topic) => `/topics/${topic.id}`}
          comparison="Previous 7 days"
        />
      </MemoryRouter>
    </ThemeProvider>,
  );

beforeEach(() => {
  marks.list = [];
  marks.asked = [];
});

describe("Over time's release lines", () => {
  it("names the release and its day on the card it is attributed to", () => {
    renderGrid([refund(PROMPT)]);
    expect(screen.getByTestId("time-card-release")).toHaveTextContent(
      "Prompt v2.4 · Dec 11",
    );
    const line = screen.getByTestId("time-card-release-line");
    expect(line).toHaveAttribute("stroke-dasharray", "2 2");
    expect(line).not.toHaveAttribute("data-expected");
    // The marks are read over the cards' own 14 days.
    expect(marks.asked.at(-1)).toEqual({
      projectId: "p1",
      window: {
        start: "2026-12-05T00:00:00.000Z",
        end: "2026-12-19T00:00:00.000Z",
      },
      options: { enabled: true },
    });
  });

  it("says a release marked as expected is, as a break", () => {
    marks.list = [
      { id: "m1", name: "Prompt v2.4", t: Date.parse("2026-12-11T21:59:00Z") },
    ];
    renderGrid([refund(PROMPT)]);
    expect(screen.getByTestId("time-card-release")).toHaveTextContent(
      "Prompt v2.4 · marked as expected",
    );
    const line = screen.getByTestId("time-card-release-line");
    expect(line).toHaveAttribute("data-expected", "true");
    expect(line).toHaveAttribute("stroke-dasharray", "4 2");
  });

  it("keeps the release's day when the mark is another change", () => {
    marks.list = [
      { id: "m1", name: "Agent 1.9", t: Date.parse("2026-12-11T23:59:00Z") },
      { id: "m2", name: "Prompt v2.4", t: Date.parse("2026-11-20T00:00:00Z") },
    ];
    renderGrid([refund(PROMPT)]);
    expect(screen.getByTestId("time-card-release")).toHaveTextContent(
      "Prompt v2.4 · Dec 11",
    );
  });

  it("reads no marks when no card draws a release", () => {
    renderGrid([refund(null)]);
    expect(screen.queryByTestId("time-card-release")).toBeNull();
    expect(marks.asked.at(-1).options).toEqual({ enabled: false });
    const grid = screen.getByRole("region", { name: "Topics over time" });
    expect(within(grid).getByText("Refund status")).toBeInTheDocument();
  });
});

describe("Over time's colours", () => {
  // An unchanged card drew its line in the purple of a new one.
  it("draws an unchanged card in the neutral chart line, not a new card's purple", () => {
    const steady = {
      ...refund(null),
      id: "track",
      name: "Track an order",
      measure: { value: 0.9, delta: 0, previous: 0.9 },
      measure_daily: DAYS.map((date) => ({ date, value: 0.9 })),
    };
    const fresh = { ...steady, id: "cancel", name: "Cancel", chips: ["new"] };
    renderGrid([steady, fresh]);
    const [first, second] = screen.getAllByTestId("time-card-line");
    expect(first).toHaveAttribute("data-tone", "new");
    expect(second).toHaveAttribute("data-tone", "same");
    expect(second.getAttribute("stroke")).not.toBe(
      first.getAttribute("stroke"),
    );
    expect(second).toHaveAttribute("stroke", theme.palette.data[1]);
    expect(screen.getByTestId("time-grid-header")).toHaveTextContent(
      "None got worse, 1 new vs previous 7 days.",
    );
    expect(screen.getByTestId("time-grid-key")).toHaveTextContent(
      "WorseBetterNewSame",
    );
  });
});
