import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({ summary: null }));

vi.mock("../whyEntry", async (importOriginal) => ({
  ...(await importOriginal()),
  useChangesSummary: () => ({ summary: state.summary }),
}));

import { getContractedApiMethods } from "src/api/contracts/api-surface";
import { Delta } from "src/sections/topics/explore/TopicAttention";
import { DetailChart } from "src/sections/topics/explore/TopicDetailSummary";
import TopicTimeline from "src/sections/topics/explore/TopicTimeline";
import ChangesPill from "../ChangesPill";
import {
  UNFILTERED_WHY,
  causeTip,
  evalChangeRequest,
  evalChangeTip,
  filteredWhyTip,
  foundNoMove,
  openInPage,
  pillText,
  pillTip,
  refLine,
  refOpens,
  releaseCompareRequest,
  seeWhyTip,
  unfilteredTip,
} from "../whyEntry";

const theme = createTheme({ palette: palette("light") });

const SAVED = {
  explanation_id: "e1",
  cause: "Prompt v2.4",
  confidence: "likely",
  direction: "down",
  clickable: true,
  create: null,
  fits: 0,
};

describe("the cause an entry point names", () => {
  it("says the cause and how sure, as the explainer does", () => {
    expect(refLine(SAVED)).toBe("Prompt v2.4 · Likely");
    expect(seeWhyTip(SAVED)).toBe("See why this changed: Prompt v2.4 · Likely");
    // The design's hero tooltip ends on the confidence word, whichever it
    // is (overview.js: whyTxt + " · " + the word).
    expect(causeTip(SAVED)).toBe("Likely cause: Prompt v2.4 · Likely");
    expect(causeTip({ ...SAVED, confidence: "very_likely" })).toBe(
      "Likely cause: Prompt v2.4 · Very likely",
    );
  });

  it("says the unfiltered explanation opens without the filters", () => {
    expect(UNFILTERED_WHY).toBe("Why (unfiltered)");
    expect(unfilteredTip(SAVED, "Sessions")).toBe(
      "Without the filter: Likely cause: Prompt v2.4 · Likely. Opens the explanation for all sessions. Your filters are not applied there.",
    );
    expect(unfilteredTip(null, "calls")).toBe(
      "Opens the explanation for all calls. Your filters are not applied there.",
    );
  });

  it("warns a filtered chip opens its saved explanation unfiltered", () => {
    // The design's chips under a filter: the cause, then that the
    // explanation covers every unit and the filter is not applied there.
    expect(filteredWhyTip(SAVED, "Sessions")).toBe(
      "See why this changed: Prompt v2.4 · Likely. Opens the explanation for all sessions. Your filters are not applied there.",
    );
    // With none saved, the chip explains the filtered units.
    const timing = { ...SAVED, explanation_id: null, cause: null, fits: 1 };
    expect(filteredWhyTip(timing, "calls")).toBe(
      "Explain this change for the filtered calls",
    );
  });

  it("counts changes that fit by timing when nothing names a cause", () => {
    const timing = {
      ...SAVED,
      explanation_id: null,
      cause: null,
      confidence: null,
      fits: 2,
    };
    expect(refOpens(timing)).toBe(true);
    expect(refLine(timing)).toBe("2 changes fit by timing");
    expect(seeWhyTip(timing)).toBe(
      "See why this changed: 2 changes fit by timing",
    );
    expect(causeTip(timing)).toBe("2 changes fit by timing");
  });

  it("says which changes the count by timing leaves out", () => {
    const timing = { clickable: true, fits: 1, unchecked: ["speech"] };
    expect(refLine(timing)).toBe(
      "1 change fit by timing · speech changes not checked",
    );
    expect(refLine({ ...timing, unchecked: [] })).toBe(
      "1 change fit by timing",
    );
    // So does a lane that could not be read, and every one is counted.
    expect(
      refLine({ ...timing, fits: 2, unchecked: [], unread: ["prompt"] }),
    ).toBe("2 changes fit by timing · prompt changes not checked");
    expect(refLine({ ...timing, unread: ["prompt"] })).toBe(
      "1 change fit by timing · prompt and speech changes not checked",
    );
    expect(refLine({ ...timing, unread: ["prompt", "tool"] })).toBe(
      "1 change fit by timing · changes from 3 sources not checked",
    );
    // A cause named from every change that was read needs no such note.
    expect(refLine({ ...SAVED, unchecked: [] })).toBe("Prompt v2.4 · Likely");
  });

  it("says Not sure yet for a saved explanation that named no cause", () => {
    const unsure = {
      explanation_id: "e9",
      cause: null,
      confidence: "timing_only",
      clickable: true,
    };
    expect(causeTip(unsure)).toBe("Not sure yet");
    expect(seeWhyTip(unsure)).toBe("See why this changed: Not sure yet");
  });

  it("asks whether a number changed when the saved run found no move", () => {
    const held = {
      ...SAVED,
      cause: "Normal ups and downs",
      confidence: null,
      direction: null,
    };
    expect(foundNoMove(held)).toBe(true);
    expect(seeWhyTip(held)).toBe("Did this change? Normal ups and downs");
    expect(foundNoMove({ ...held, direction: "up" })).toBe(false);
    // Nothing saved is not a run that found nothing.
    expect(foundNoMove({ explanation_id: null, direction: null })).toBe(false);
  });

  it("keeps family words as they are, and says nothing without a ref", () => {
    const overlap = {
      ...SAVED,
      cause: "Two changes at once",
      confidence: "cant_separate",
    };
    // Not a single cause: no "Likely cause".
    expect(causeTip(overlap)).toBe("Two changes at once · Can't separate yet");
    expect(refLine(null)).toBe("");
    expect(refOpens(null)).toBe(false);
    expect(refOpens({ clickable: false })).toBe(false);
    expect(seeWhyTip(null)).toBe("See why this changed");
  });
});

describe("the bodies entry points start an explanation with", () => {
  it("compares a live topic before and after a release, 21 days a side at most", () => {
    const body = releaseCompareRequest({
      projectId: "p1",
      topicId: "t1",
      lens: "want",
      measure: "resolution_rate",
      markerId: "m1",
      start: "2026-09-01T00:00:00.000Z",
      end: "2026-12-01T00:00:00.000Z",
    });
    expect(body).toEqual({
      project_id: "p1",
      metric: {
        type: "topic_measure",
        id: "resolution_rate",
        topic_id: "t1",
        lens: "want",
      },
      start: "2026-11-10T00:00:00.000Z",
      end: "2026-12-01T00:00:00.000Z",
      bucket: "day",
      compare: "before_marker",
      marker_id: "m1",
    });
    expect(releaseCompareRequest({ projectId: "p1" })).toBeNull();
  });
});

describe("the changes pill", () => {
  function Landed() {
    const { pathname, state: opened } = useLocation();
    return <div data-testid="landed">{`${pathname} ${opened?.from}`}</div>;
  }
  const renderPill = () =>
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/topics"]}>
          <Routes>
            <Route path="/topics" element={<ChangesPill projectId="p1" />} />
            <Route path="*" element={<Landed />} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>,
    );

  it("names the count with a warning dot and opens What changed", () => {
    state.summary = {
      changes: 4,
      moved: 1,
      tooltip: "4 changes moved a number · 7 detected",
    };
    renderPill();
    const pill = screen.getByTestId("why-changes-pill");
    expect(pill).toHaveTextContent(/^4 changes$/);
    // The tooltip's words, on the pill while the tooltip is closed.
    expect(pill).toHaveAttribute(
      "title",
      "4 changes moved a number · 7 detected. Opens What changed.",
    );
    fireEvent.click(pill);
    expect(screen.getByTestId("landed")).toHaveTextContent(
      "/dashboard/insights/p1/reports/why topics",
    );
  });

  it("shows nothing when no change moved a number or the count is not known", () => {
    state.summary = {
      changes: 0,
      moved: 1,
      tooltip: "0 changes moved a number · 3 detected",
      events: [{ id: "tool:a" }, { id: "kb:b" }, { id: "model:c" }],
    };
    renderPill();
    expect(screen.queryByTestId("why-changes-pill")).toBeNull();
    state.summary = null;
    renderPill();
    expect(screen.queryByTestId("why-changes-pill")).toBeNull();
  });

  it("words the pill and its tooltip without the server's text too", () => {
    expect(pillText({ changes: 1 })).toBe("1 change");
    expect(pillTip({ changes: 2, moved: 0, tooltip: "" })).toBe(
      "2 changes moved a number. Opens What changed.",
    );
    expect(pillTip({ changes: 0 })).toBe("");
  });

  it("reads a contracted route", () => {
    expect(getContractedApiMethods("/tracer/why/changes-summary/")).toEqual([
      "get",
    ]);
  });
});

describe("a change chip that opens the explainer", () => {
  const measure = { unit: "pct", higher_is_better: true };
  const reading = { delta: -0.31, previous: 0.92 };

  it("stays text, stops the row's click, and says what it opens", async () => {
    const onWhy = vi.fn();
    const onRow = vi.fn();
    render(
      <ThemeProvider theme={theme}>
        <div onClick={onRow} role="presentation">
          <Delta
            reading={reading}
            measure={measure}
            comparison="Previous 7 days"
            compact
            onWhy={onWhy}
            whyTip={seeWhyTip(SAVED)}
          />
        </div>
      </ThemeProvider>,
    );
    const chip = screen.getByTestId("why-delta-link");
    expect(chip).toHaveAttribute("role", "link");
    fireEvent.click(chip);
    expect(onWhy).toHaveBeenCalledTimes(1);
    expect(onRow).not.toHaveBeenCalled();
    fireEvent.keyDown(chip, { key: "Enter" });
    expect(onWhy).toHaveBeenCalledTimes(2);
    fireEvent.mouseOver(chip);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "See why this changed: Prompt v2.4 · Likely",
    );
  });

  it("is plain text without a way in", () => {
    render(
      <ThemeProvider theme={theme}>
        <Delta reading={reading} measure={measure} compact />
      </ThemeProvider>,
    );
    expect(screen.queryByTestId("why-delta-link")).toBeNull();
  });
});

describe("a release line on the topic chart", () => {
  const series = [
    { day: "2026-11-23", sessions: 100, resolution: 0.92 },
    { day: "2026-11-24", sessions: 100, resolution: 0.91 },
    { day: "2026-11-25", sessions: 100, resolution: 0.62 },
  ];

  it("opens its explanation from its label", () => {
    const onOpen = vi.fn();
    render(
      <ThemeProvider theme={theme}>
        <DetailChart
          series={series}
          marker={{
            cohorts: [
              { date: "2026-11-23", label: "Before" },
              { date: "2026-11-25", label: "Prompt v2.4", onOpen },
            ],
          }}
        />
      </ThemeProvider>,
    );
    const label = screen.getByTestId("topic-release-why");
    expect(label.tagName).toBe("BUTTON");
    expect(label).toHaveTextContent(/^Prompt v2.4 · first seen/);
    expect(label).toHaveAttribute(
      "title",
      "See why this changed around Prompt v2.4",
    );
    fireEvent.click(label);
    expect(onOpen).toHaveBeenCalledTimes(1);
    // The hover card of the release's day names the release too.
    const chart = screen.getByRole("slider", {
      name: "Inspect daily sessions",
    });
    fireEvent.focus(chart);
    expect(screen.getByTestId("detail-chart-tip")).toHaveTextContent(
      "Prompt v2.4",
    );
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    expect(screen.getByTestId("detail-chart-tip")).not.toHaveTextContent(
      "Prompt v2.4",
    );
  });

  it("names a recorded release by its day, as the design labels it", () => {
    render(
      <ThemeProvider theme={theme}>
        <DetailChart
          series={series}
          marker={{
            cohorts: [
              { date: "2026-11-23", label: "Before" },
              { date: "2026-11-25", label: "Prompt v2.4", release: true },
            ],
          }}
        />
      </ThemeProvider>,
    );
    expect(screen.getByText(/^Prompt v2.4 · Nov 25$/)).toBeInTheDocument();
  });

  it("stays a label without one", () => {
    render(
      <ThemeProvider theme={theme}>
        <DetailChart
          series={series}
          marker={{
            cohorts: [
              { date: "2026-11-23", label: "Before" },
              { date: "2026-11-25", label: "Prompt v2.4" },
            ],
          }}
        />
      </ThemeProvider>,
    );
    expect(screen.queryByTestId("topic-release-why")).toBeNull();
    expect(screen.getByText(/^Prompt v2.4 · first seen/)).toBeInTheDocument();
  });
});

describe("releases on the Over time chart", () => {
  const days = ["2026-11-23", "2026-11-24", "2026-11-25"];
  const topicRow = {
    id: "t1",
    name: "Refund status",
    sparkline: days.map((date) => ({ date, value: 10 })),
    daily: days.map((date, i) => ({ date, value: [0.9, 0.9, 0.6][i] })),
  };
  const renderTimeline = (releases) =>
    render(
      <ThemeProvider theme={theme}>
        <TopicTimeline
          topics={[topicRow]}
          measure={{ label: "Resolution rate", unit: "pct" }}
          releases={releases}
        />
      </ThemeProvider>,
    );

  it("draws each release in its days, and names it on its day", () => {
    renderTimeline([
      { id: "m1", name: "Prompt v2.4", t: Date.parse("2026-11-24T22:00:00Z") },
      // Outside the chart's days: not drawn.
      { id: "m0", name: "Prompt v2.3", t: Date.parse("2026-11-01T10:00:00Z") },
    ]);
    const labels = screen.getAllByTestId("timeline-release");
    expect(labels.map((label) => label.textContent)).toEqual([
      "Prompt v2.4 · Nov 24",
    ]);
    const chart = screen.getByRole("slider", { name: "Resolution rate" });
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    expect(screen.getByTestId("timeline-readout-day")).toHaveTextContent(
      /· Release: Prompt v2\.4$/,
    );
    expect(chart.getAttribute("aria-valuetext")).toContain(
      "Release: Prompt v2.4",
    );
  });

  it("draws none without releases", () => {
    renderTimeline([]);
    expect(screen.queryByTestId("timeline-release")).toBeNull();
  });
});

describe("a chip's Open in", () => {
  it("opens a new kind of request's topic, a gateway change and an eval", () => {
    const cancel = {
      kind: "traffic",
      diff: { topic_id: "t9", lens: "want", name: "Cancel subscription" },
    };
    expect(openInPage(cancel, "p1")).toEqual([
      "/dashboard/insights/p1/topics/want/t9?source=live",
      "Open in Topics",
    ]);
    // Without the project, or a topic, there is no topic page to open.
    expect(openInPage(cancel, null)).toBeNull();
    expect(openInPage({ kind: "traffic", diff: null }, "p1")).toBeNull();
    expect(openInPage({ kind: "gateway" }, "p1")).toEqual([
      "/dashboard/gateway",
      "Open in Gateway",
    ]);
    expect(openInPage({ kind: "eval" }, "p1")[1]).toBe("Open in Evals");
    expect(openInPage({ kind: "kb" }, "p1")).toBeNull();
    // A model or tool change is read from the spans Tracing lists.
    for (const kind of ["model", "tool"]) {
      expect(openInPage({ kind }, "p1")).toEqual([
        "/dashboard/observe/p1/llm-tracing",
        "Open in Tracing",
      ]);
      expect(openInPage({ kind }, null)).toBeNull();
    }
  });
});

describe("Why did the eval change?", () => {
  it("explains the eval's own number over the view's days, by its id", () => {
    const id = "7d9f3c1e-0000-4000-8000-000000000001";
    expect(
      evalChangeRequest({
        projectId: "p1",
        evalId: id,
        start: "2026-11-18T00:00:00Z",
        end: "2026-12-02T00:00:00Z",
      }),
    ).toEqual({
      project_id: "p1",
      metric: { type: "eval_metric", id },
      start: "2026-11-18T00:00:00.000Z",
      end: "2026-12-02T00:00:00.000Z",
      bucket: "day",
    });
    // A longer view reads its last 42 days, as the server takes them.
    expect(
      evalChangeRequest({
        projectId: "p1",
        evalId: id,
        start: "2026-09-01T00:00:00Z",
        end: "2026-12-02T00:00:00Z",
      }).start,
    ).toBe("2026-10-21T00:00:00.000Z");
    expect(evalChangeRequest({ projectId: "p1" })).toBeNull();
  });

  it("names the version and the day it started", () => {
    expect(
      evalChangeTip({ label: "Tone v4", at: "2026-11-27T09:00:00+00:00" }),
    ).toBe("Tone v4 started Nov 27. See why the eval changed.");
    expect(evalChangeTip({ label: "", at: null })).toBe(
      "A new version started. See why the eval changed.",
    );
  });
});
