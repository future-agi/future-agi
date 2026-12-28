import React from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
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

// The project's model switches: none unless a test sets them.
const switched = vi.hoisted(() => ({ list: [] }));
vi.mock("src/sections/topics/why/modelSwitches", async (importOriginal) => ({
  ...(await importOriginal()),
  useModelSwitches: () => switched.list,
}));

import LiveTimeGrid from "../LiveTimeGrid";
import { shortDay } from "../../exploreModel";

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
  switched.list = [];
});

describe("Over time's model switch", () => {
  it("marks its day on every card and names it once above them", () => {
    switched.list = [
      { id: "s", name: "gpt-4o → gpt-5.1", t: Date.parse("2026-12-16T01:00Z") },
    ];
    renderGrid([
      refund(null),
      { ...refund(PROMPT), id: "other", name: "Other" },
    ]);
    expect(screen.getAllByTestId("time-card-switch-line")).toHaveLength(2);
    expect(screen.getByTestId("time-grid-switch")).toHaveTextContent(
      "gpt-4o → gpt-5.1 · Dec 16",
    );
  });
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

describe("Over time's order and chips", () => {
  const steady = (id, sessions) => ({
    ...refund(null),
    id,
    name: id,
    sessions,
    measure: { value: 0.9, delta: 0.001, previous: 0.9 },
    measure_daily: DAYS.map((date) => ({ date, value: 0.9 })),
  });

  // QA: unchanged cards came in the server's change order (Change delivery
  // address 3.4k third, Track an order 47.9k eighth); the design orders
  // them by size after the changed ones (overview.js:2612).
  it("puts the changed cards first, then the unchanged ones by size", () => {
    renderGrid([
      steady("small", 3400),
      refund(null),
      steady("big", 47900),
      steady("mid", 9000),
    ]);
    const names = screen
      .getAllByRole("link")
      .map((card) => card.getAttribute("href"));
    expect(names).toEqual([
      "/topics/refund",
      "/topics/big",
      "/topics/mid",
      "/topics/small",
    ]);
  });

  // QA: at 14 days "3 got better" compared with a near-empty previous
  // window (Warranty 52% vs 38%); a change the server cannot tell from
  // noise is not called better or worse.
  it("calls no card better or worse on a change the server finds no sign of", () => {
    const thin = {
      ...steady("warranty", 900),
      measure: { value: 0.52, previous: 0.38, delta: 0.14, significant: false },
    };
    renderGrid([thin, refund(null)]);
    const tones = screen
      .getAllByRole("link")
      .map((card) => card.getAttribute("data-tone"));
    expect(tones).toEqual(["worse", "same"]);
    expect(screen.getByTestId("time-grid-header")).toHaveTextContent(
      "1 got worse vs previous 7 days.",
    );
  });

  // QA: the New card had no New chip (overview.js:2626).
  it("marks a new card New, with when it was first seen", async () => {
    const fresh = {
      ...steady("cancel", 7369),
      chips: ["new"],
      first_seen_at: "2026-12-14T03:00:00Z",
    };
    renderGrid([fresh, steady("track", 47900)]);
    const chips = screen.getAllByTestId("time-card-new");
    expect(chips).toHaveLength(1);
    expect(chips[0]).toHaveTextContent("New");
    fireEvent.mouseOver(within(chips[0]).getByText("New"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      `New since ${shortDay("2026-12-14T03:00:00Z")}`,
    );
  });
});

describe("Over time's day readout", () => {
  const hoverDay = (chart, index, days = 14) => {
    vi.spyOn(chart, "getBoundingClientRect").mockReturnValue({
      left: 0,
      top: 0,
      width: 140,
      height: 64,
      right: 140,
      bottom: 64,
    });
    fireEvent.mouseMove(chart, { clientX: ((index + 0.5) * 140) / days });
  };

  // charts.js:339: the card names the change against the day before, and
  // says nothing under half a point.
  it("names the change against the day before, only from half a point", async () => {
    renderGrid([refund(null)]);
    const chart = screen.getByTestId("time-card-chart");
    hoverDay(chart, 7);
    expect(await screen.findByTestId("time-card-readout")).toHaveTextContent(
      "−32 pts vs the day before",
    );
    hoverDay(chart, 3);
    await waitFor(() =>
      expect(screen.getByTestId("time-card-readout")).toHaveTextContent(
        "Dec 8",
      ),
    );
    expect(screen.getByTestId("time-card-readout")).not.toHaveTextContent(
      "vs the day before",
    );
  });

  it("draws no rate for a day of a few sessions, and says so on hover", async () => {
    const quiet = {
      ...refund(null),
      trend: DAYS.map((date, i) => ({ date, value: i === 13 ? 1 : 1700 })),
      measure_daily: DAYS.map((date, i) => ({ date, value: i === 13 ? 0 : 1 })),
    };
    renderGrid([quiet]);
    // Thirteen points: the day whose one session failed is not a fall to 0%.
    const path = screen.getByTestId("time-card-line").getAttribute("d");
    expect(path.match(/[ML]/g)).toHaveLength(13);
    hoverDay(screen.getByTestId("time-card-chart"), 13);
    const readout = await screen.findByTestId("time-card-readout");
    expect(readout).toHaveTextContent("Resolution rate: too few for a rate");
    expect(readout).toHaveTextContent("1 sessions");
  });

  it("draws no rate for a busy day an eval scored only a few sessions of", async () => {
    const sampled = {
      ...refund(null),
      trend: DAYS.map((date) => ({ date, value: 40 })),
      measure_daily: DAYS.map((date, i) => ({
        date,
        value: i % 2,
        readings: i < 3 ? 12 : 2,
      })),
    };
    renderGrid([sampled]);
    const path = screen.getByTestId("time-card-line").getAttribute("d");
    expect(path.match(/[ML]/g)).toHaveLength(3);
    hoverDay(screen.getByTestId("time-card-chart"), 13);
    const readout = await screen.findByTestId("time-card-readout");
    expect(readout).toHaveTextContent("too few readings for a rate");
    expect(readout).toHaveTextContent("40 sessions");
  });

  // QA: the cards ended on today's empty day ("Dec 20 · no reading").
  it("leaves out today while it holds nothing yet", () => {
    const isoDay = (ms) => new Date(ms).toISOString().slice(0, 10);
    const today = isoDay(Date.now());
    const days = Array.from({ length: 14 }, (_, i) =>
      isoDay(Date.parse(today) - (13 - i) * 864e5),
    );
    renderGrid([
      {
        ...refund(null),
        trend: days.map((date, i) => ({ date, value: i === 13 ? 0 : 1700 })),
        measure_daily: days.map((date, i) => ({
          date,
          value: i === 13 ? null : 0.9,
        })),
      },
    ]);
    expect(screen.getByTestId("time-card-days")).toHaveTextContent(
      shortDay(days[12]),
    );
    expect(screen.getByTestId("time-card-days")).not.toHaveTextContent(
      shortDay(days[13]),
    );
  });
});
