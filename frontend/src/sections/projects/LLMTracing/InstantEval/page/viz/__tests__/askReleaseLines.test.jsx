import React from "react";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { render } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { markersInWindow } from "src/sections/insights-hub/why/releaseMarkers";
import { AskTimeline } from "../index";
import { releaseMarks } from "../AskTimeline";
import { summarizeRecords } from "../askSummary";
import { QUESTIONS, RESOLVED, syntheticRun } from "./fixtures/syntheticRun";

vi.mock("src/components/iconify", () => ({ default: () => null }));

// The charts stop a window at "now"; pin it to the synthetic run's evening.
beforeAll(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 9, 15, 18, 30));
});
afterAll(() => vi.useRealTimers());

const theme = createTheme({ palette: palette("light"), typography });
const run = syntheticRun();

const release = (id, name, date) => ({ id, name, t: date.getTime() });

function renderTimeline(props = {}) {
  return render(
    <ThemeProvider theme={theme}>
      <AskTimeline
        records={run.records}
        questions={QUESTIONS}
        focus={{ configId: RESOLVED, answer: null }}
        window={run.window}
        running={false}
        onFocus={vi.fn()}
        onSelect={vi.fn()}
        onOpen={vi.fn()}
        {...props}
      />
    </ThemeProvider>,
  );
}

// Generated ids differ from one render to the next.
const markup = (container) =>
  container.innerHTML.replace(/:r[0-9a-z]+:|«r[0-9a-z]+»|mui-\d+/g, "id");

describe("AskTimeline releases", () => {
  it("renders unchanged with no releases", () => {
    const before = renderTimeline();
    const plain = markup(before.container);
    before.unmount();
    const empty = renderTimeline({ releases: [] });
    expect(markup(empty.container)).toBe(plain);
    expect(
      empty.container.querySelector("[data-testid='ask-release-line']"),
    ).toBeNull();
    // The chart's name ends as it did before releases were drawn, and it
    // has no description.
    const chart = empty.container.querySelector("svg[role='img']");
    expect(chart).toHaveAttribute(
      "aria-label",
      expect.stringMatching(/Enter to select one\.$/),
    );
    expect(chart).not.toHaveAttribute("aria-describedby");
  });

  it("draws a dashed line labelled with the release's name and day", () => {
    const { container } = renderTimeline({
      releases: [release("m1", "v1.4.2", new Date(2026, 9, 14, 12))],
    });
    const lines = container.querySelectorAll(
      "svg[role='img'] [data-testid='ask-release-line']",
    );
    expect(lines).toHaveLength(1);
    expect(lines[0].querySelector("line")).toHaveAttribute(
      "stroke-dasharray",
      "4 3",
    );
    expect(lines[0]).toHaveTextContent("v1.4.2 · Oct 14");
    // Screen readers hear it too.
    const chart = container.querySelector("svg[role='img']");
    expect(chart).toHaveAccessibleDescription("Releases: v1.4.2 on Oct 14");
  });

  it("leaves out a release at the window's end", () => {
    // A window that ends at 17:00, and a release at exactly 17:00.
    const cut = [run.window[0], new Date(2026, 9, 15, 17).toISOString()];
    const markers = [
      {
        id: "m1",
        name: "v1.4.2",
        at: new Date(2026, 9, 15, 12).toISOString(),
      },
      {
        id: "m2",
        name: "v1.5.0",
        at: new Date(2026, 9, 15, 17).toISOString(),
      },
    ];
    const lines = (container) =>
      container.querySelectorAll(
        "svg[role='img'] [data-testid='ask-release-line']",
      );
    // Drawn as given, both fit the timeline's columns: the window's end is
    // inside its last column or on that column's right edge.
    const both = renderTimeline({
      window: cut,
      releases: markersInWindow(markers),
    });
    expect(lines(both.container)).toHaveLength(2);
    both.unmount();
    // Read over the window, as the run view reads them: the end is left
    // out, so the release at it is not drawn.
    const { container } = renderTimeline({
      window: cut,
      releases: markersInWindow(markers, cut),
    });
    expect(lines(container)).toHaveLength(1);
    expect(lines(container)[0]).toHaveTextContent("v1.4.2 · Oct 15");
  });

  it("leaves out a release outside the window", () => {
    const { container } = renderTimeline({
      releases: [release("m0", "v1.3.0", new Date(2026, 8, 1, 12))],
    });
    expect(
      container.querySelector("[data-testid='ask-release-line']"),
    ).toBeNull();
  });
});

describe("AskTimeline releases over a run's counts", () => {
  const HOUR = 60 * 60 * 1000;
  // 91 hour-long bins, merged two to a column: 45 columns of two hours and
  // a last one of a single hour.
  const first = new Date(2026, 9, 11).getTime();
  const bins = Array.from({ length: 91 }, (_, i) => ({
    t: first + i * HOUR,
    n: 2,
    pending: 0,
    errors: 0,
    failed: 0,
    counts: { [RESOLVED]: { Yes: 1, No: 1 } },
  }));
  const summary = {
    ...summarizeRecords({
      records: run.records,
      questions: QUESTIONS,
      window: run.window,
      unit: "sessions",
    }),
    timeline: { bin_ms: HOUR, from: first, to: first + 91 * HOUR, bins },
  };

  it("draws a release in the shorter last column by that column's own span", () => {
    const lastStart = first + 90 * HOUR;
    const { container } = renderTimeline({
      records: undefined,
      window: undefined,
      summary,
      releases: [
        { id: "m0", name: "v1", t: first },
        { id: "m1", name: "v2", t: lastStart },
        { id: "m2", name: "v3", t: lastStart + HOUR / 2 },
        { id: "m3", name: "v4", t: lastStart + HOUR },
      ],
    });
    const [atFirst, atLast, inLast, atEnd] = [
      ...container.querySelectorAll(
        "svg[role='img'] [data-testid='ask-release-line'] line",
      ),
    ].map((line) => Number(line.getAttribute("x1")));
    // Every column is drawn as wide as the others: 45 before the last.
    const column = (atLast - atFirst) / 45;
    expect(column).toBeGreaterThan(0);
    // The last column, an hour long, is still a column wide, and a release
    // half an hour into it is drawn halfway across it.
    expect(atEnd - atLast).toBeCloseTo(column, 6);
    expect(inLast - atLast).toBeCloseTo(column / 2, 6);
  });
});

describe("releaseMarks", () => {
  const HOUR = 60 * 60 * 1000;
  const start = new Date(2026, 9, 14).getTime();
  const geometry = {
    columns: Array.from({ length: 24 }, (_, i) => ({
      index: i,
      start: start + i * HOUR,
      end: start + (i + 1) * HOUR,
    })),
    colW: 20,
    x0: 36,
    width: 36 + 24 * 20,
  };

  it("places a release by its time across the columns", () => {
    const [mark] = releaseMarks({
      ...geometry,
      releases: [{ id: "m1", name: "v2", t: start + 3.5 * HOUR }],
    });
    expect(mark.x).toBe(36 + 3.5 * 20);
    expect(mark.anchor).toBe("start");
    expect(mark.text).toBe("v2 · Oct 14");
  });

  it("turns a label near the right edge to end at its line", () => {
    const [mark] = releaseMarks({
      ...geometry,
      releases: [{ id: "m1", name: "v2.0.0-final", t: start + 23 * HOUR }],
    });
    expect(mark.anchor).toBe("end");
    expect(mark.textX).toBe(mark.x - 4);
  });

  it("gives nothing with no releases or no columns", () => {
    expect(releaseMarks({ ...geometry, releases: [] })).toEqual([]);
    expect(
      releaseMarks({
        ...geometry,
        colW: 0,
        releases: [{ id: "m1", name: "v2", t: start }],
      }),
    ).toEqual([]);
    expect(
      releaseMarks({
        ...geometry,
        columns: [],
        releases: [{ id: "m1", name: "v2", t: start }],
      }),
    ).toEqual([]);
  });

  it("places a release inside a day column 23 hours long (a DST change)", () => {
    // Day columns: the first day is 23 hours, the next 24.
    const columns = [
      { index: 0, start, end: start + 23 * HOUR },
      { index: 1, start: start + 23 * HOUR, end: start + 47 * HOUR },
    ];
    const [atMidnight, midday] = releaseMarks({
      columns,
      colW: 100,
      x0: 0,
      width: 400,
      releases: [
        { id: "m1", name: "v1", t: start + 23 * HOUR },
        { id: "m2", name: "v2", t: start + 35 * HOUR },
      ],
    });
    // On the column edge, and halfway through the second day.
    expect(atMidnight.x).toBe(100);
    expect(midday.x).toBe(150);
  });

  it("places a release by the last column's own, shorter, span", () => {
    // Four-hour columns, the last one cut to an hour.
    const columns = [
      { index: 0, start, end: start + 4 * HOUR },
      { index: 1, start: start + 4 * HOUR, end: start + 5 * HOUR },
    ];
    const [mark] = releaseMarks({
      columns,
      colW: 40,
      x0: 36,
      width: 400,
      releases: [{ id: "m1", name: "v2", t: start + 4.5 * HOUR }],
    });
    expect(mark.x).toBe(36 + 40 + 20);
  });
});
