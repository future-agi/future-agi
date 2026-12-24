import React from "react";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { AskHeatmap, AskPatterns, AskTimeline } from "../index";
import { pointsText } from "../askAnswers";
import { marginOfError } from "../askStats";
import { summarizeRecords } from "../askSummary";
import {
  QUESTIONS,
  RESOLVED,
  SURE_OUTAGE_COUNT,
  syntheticRun,
} from "./fixtures/syntheticRun";

vi.mock("src/components/iconify", () => ({ default: () => null }));

// The charts stop a window at "now"; pin it to the synthetic run's evening.
beforeAll(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 9, 15, 18, 30));
});
afterAll(() => vi.useRealTimers());

const theme = createTheme({ palette: palette("light"), typography });
const run = syntheticRun();
// What stands out in the hub lists groups of 30 rows or more.
const sure = syntheticRun({ outage: SURE_OUTAGE_COUNT });
const HUB = {
  inHub: true,
  projectId: "project-1",
  hasReports: true,
  setProject: () => {},
};

function renderViz(Component, { hub = false, ...props } = {}) {
  const chart = (
    <ThemeProvider theme={theme}>
      <Component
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
    </ThemeProvider>
  );
  return render(
    hub ? (
      <InsightsHubContext.Provider value={HUB}>
        {chart}
      </InsightsHubContext.Provider>
    ) : (
      chart
    ),
  );
}

describe("a chart card's caption", () => {
  it("sits in an ⓘ beside the title inside the hub, with no caption line", async () => {
    renderViz(AskTimeline, { hub: true });
    const card = screen.getByRole("region", { name: "Timeline of answers" });
    expect(
      within(card).getByRole("heading", { name: "Timeline" }),
    ).toBeInTheDocument();
    expect(within(card).queryByText(/One square per session/)).toBeNull();
    const info = within(card).getByLabelText("About Timeline");
    fireEvent.mouseOver(info);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /One square per session · 4-hour columns/,
    );
  });

  it("stays a line under the title on Observe", () => {
    renderViz(AskTimeline);
    const card = screen.getByRole("region", { name: "Timeline of answers" });
    expect(
      within(card).getByText(/One square per session · 4-hour columns/),
    ).toBeInTheDocument();
    expect(within(card).queryByLabelText("About Timeline")).toBeNull();
  });
});

describe("the heatmap inside the hub", () => {
  it("starts collapsed to its title, without its grid or controls", () => {
    renderViz(AskHeatmap, { hub: true });
    const card = screen.getByRole("region", { name: "Heatmap of answers" });
    const toggle = within(card).getByRole("button", {
      name: "Heatmap: day × hour",
    });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(within(card).queryByRole("img")).toBeNull();
    expect(within(card).queryByRole("combobox")).toBeNull();
  });

  it("opens on the problem answer, with Rows and Colour, and closes again", async () => {
    renderViz(AskHeatmap, { hub: true });
    const card = screen.getByRole("region", { name: "Heatmap of answers" });
    fireEvent.click(
      within(card).getByRole("button", { name: "Heatmap: day × hour" }),
    );
    const toggle = within(card).getByRole("button", { name: "Heatmap" });
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(
      within(card).getByRole("img", { name: /^Share of “No” by day and hour/ }),
    ).toBeInTheDocument();
    expect(
      within(card).getByRole("combobox", { name: "Rows" }),
    ).toBeInTheDocument();
    expect(
      within(card).getByRole("combobox", { name: "Colour" }),
    ).toHaveTextContent("% “No”");
    // How to read it is in the ⓘ, not a line under the title.
    expect(within(card).queryByText(/click a cell for its/)).toBeNull();
    fireEvent.mouseOver(within(card).getByLabelText("About Heatmap"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^Share of “No” per cell/,
    );
    fireEvent.click(toggle);
    expect(
      within(card).getByRole("button", { name: "Heatmap: day × hour" }),
    ).toHaveAttribute("aria-expanded", "false");
    expect(within(card).queryByRole("img")).toBeNull();
  });

  it("is always open on Observe, with its caption under the title", () => {
    renderViz(AskHeatmap);
    const card = screen.getByRole("region", { name: "Heatmap of answers" });
    expect(within(card).queryByRole("button", { name: /^Heatmap/ })).toBeNull();
    expect(
      within(card).getByRole("img", { name: /^Share of “No” by day and hour/ }),
    ).toBeInTheDocument();
    expect(
      within(card).getByText(/^Share of “No” per cell/),
    ).toBeInTheDocument();
  });

  it("shades the problem answer it is given when no answer is in focus", () => {
    renderViz(AskHeatmap, { problemAnswer: "Yes" });
    expect(
      screen.getByRole("img", { name: /^Share of “Yes” by day and hour/ }),
    ).toBeInTheDocument();
  });

  it("keys a cell with too few answers as a flat grey Few", () => {
    renderViz(AskHeatmap, { hub: true });
    const card = screen.getByRole("region", { name: "Heatmap of answers" });
    fireEvent.click(
      within(card).getByRole("button", { name: "Heatmap: day × hour" }),
    );
    expect(within(card).getByText("Few")).toBeInTheDocument();
    expect(card.querySelector('[data-few="flat"]')).not.toBeNull();
    expect(within(card).queryByText(/^Fewer than 3 answered$/)).toBeNull();
  });

  it("shades by volume when Colour is Count", () => {
    const onFocus = vi.fn();
    renderViz(AskHeatmap, { hub: true, onFocus });
    const card = screen.getByRole("region", { name: "Heatmap of answers" });
    fireEvent.click(
      within(card).getByRole("button", { name: "Heatmap: day × hour" }),
    );
    fireEvent.mouseDown(within(card).getByRole("combobox", { name: "Colour" }));
    fireEvent.click(screen.getByRole("option", { name: "Count" }));
    expect(onFocus).not.toHaveBeenCalled();
    expect(
      within(card).getByRole("combobox", { name: "Colour" }),
    ).toHaveTextContent("Count");
    expect(
      within(card).getByRole("img", { name: / by day and hour, .+ in all\./ }),
    ).toBeInTheDocument();
    expect(within(card).queryByText("Few")).toBeNull();
  });

  it("offers no Count colour on Observe", () => {
    renderViz(AskHeatmap);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Colour" }));
    expect(screen.queryByRole("option", { name: "Count" })).toBeNull();
  });
});

describe("the timeline legend inside the hub", () => {
  it("rings the problem answer and moves its hint into tooltips", async () => {
    renderViz(AskTimeline, { hub: true, problemAnswer: "No" });
    const card = screen.getByRole("region", { name: "Timeline of answers" });
    expect(within(card).queryByText("Click an answer to focus it.")).toBeNull();
    const no = within(card).getByRole("button", { name: /^No/ });
    expect(no).toHaveAttribute("data-problem", "true");
    const yes = within(card).getByRole("button", { name: /^Yes/ });
    expect(yes).not.toHaveAttribute("data-problem");
    fireEvent.mouseOver(no);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Problem answer: the one you want less of. Click to focus it",
    );
  });

  it("rings Yes on a run whose problem answer is Yes, and none on a neutral one", () => {
    const { unmount } = renderViz(AskTimeline, {
      hub: true,
      problemAnswer: "Yes",
    });
    let card = screen.getByRole("region", { name: "Timeline of answers" });
    const yes = within(card).getByRole("button", { name: /^Yes/ });
    expect(yes).toHaveAttribute("data-problem", "true");
    const no = within(card).getByRole("button", { name: /^No/ });
    expect(no).not.toHaveAttribute("data-problem");
    unmount();
    renderViz(AskTimeline, { hub: true, problemAnswer: null });
    card = screen.getByRole("region", { name: "Timeline of answers" });
    expect(card.querySelector('[data-problem="true"]')).toBeNull();
  });

  it("keeps its hint line and plain swatches on Observe", () => {
    renderViz(AskTimeline);
    const card = screen.getByRole("region", { name: "Timeline of answers" });
    expect(
      within(card).getByText("Click an answer to focus it."),
    ).toBeInTheDocument();
    expect(card.querySelector('[data-problem="true"]')).toBeNull();
  });
});

describe("what stands out inside the hub", () => {
  it("measures a margin and a gap in points", () => {
    // A share: 0.098 is ±9.8 points.
    expect(marginOfError(100, 0.5)).toBeCloseTo(0.098, 3);
    expect(marginOfError(0, 0.5)).toBeNull();
    expect(pointsText(0.123)).toBe("+12");
    expect(pointsText(-0.08)).toBe("−8");
  });

  it("reads numbers first, with an All tick, delta chips and its test in the ⓘ", async () => {
    const onSelect = vi.fn();
    // The hub lists groups of 30 rows or more: a run with a large outage.
    renderViz(AskPatterns, { hub: true, onSelect, records: sure.records });
    const card = screen.getByRole("region", { name: "Patterns" });
    const list = await within(card).findByRole("list", {
      name: "Strongest patterns",
    });
    const rows = within(list).getAllByRole("button");
    expect(rows.length).toBeGreaterThan(0);
    expect(rows[0]).toHaveTextContent(/\d+% No · \d+ of \d+/);
    expect(rows[0].querySelector("[data-delta]")).not.toBeNull();
    expect(rows[0].querySelector("[data-overall-tick]")).not.toBeNull();
    expect(within(card).getByLabelText(/^All: \d+% No$/)).toBeInTheDocument();
    expect(within(card).queryByText(/^Each holds after correcting/)).toBeNull();
    fireEvent.mouseOver(within(card).getByLabelText("About What stands out"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /Each holds after correcting for/,
    );
    fireEvent.click(rows[0]);
    expect(onSelect).toHaveBeenCalledTimes(1);
  });

  it("names a topic group as Topic is …", async () => {
    const summary = summarizeRecords({
      records: run.records,
      questions: QUESTIONS,
    });
    const topic = {
      key: "topic-1",
      label: "Refund status",
      n: 30,
      errors: 0,
      failed: 0,
      pending: 0,
      counts: { [RESOLVED]: { No: 30 } },
    };
    renderViz(AskPatterns, {
      hub: true,
      records: undefined,
      summary: { ...summary, groups: { ...summary.groups, topic: [topic] } },
      focus: { configId: RESOLVED, answer: "No" },
    });
    const card = screen.getByRole("region", { name: "Patterns" });
    const list = await within(card).findByRole("list", {
      name: "Strongest patterns",
    });
    expect(
      within(list).getByText("Topic is Refund status"),
    ).toBeInTheDocument();
  });

  it("tones no delta on a neutral question", async () => {
    renderViz(AskPatterns, {
      hub: true,
      problemAnswer: null,
      records: sure.records,
    });
    const card = screen.getByRole("region", { name: "Patterns" });
    const list = await within(card).findByRole("list", {
      name: "Strongest patterns",
    });
    const tones = [...list.querySelectorAll("[data-delta]")].map(
      (chip) => chip.dataset.delta,
    );
    expect(tones.length).toBeGreaterThan(0);
    expect(new Set(tones)).toEqual(new Set(["flat"]));
  });

  it("keeps its sentences and Show buttons on Observe", async () => {
    renderViz(AskPatterns);
    const card = screen.getByRole("region", { name: "Patterns" });
    const list = await within(card).findByRole("list", {
      name: "Strongest patterns",
    });
    expect(
      within(list).getAllByRole("button", { name: /^Show \d+$/ }).length,
    ).toBeGreaterThan(0);
    expect(within(card).getByText(/^Each holds after correcting/)).toBeTruthy();
    expect(within(card).queryByLabelText(/^All: /)).toBeNull();
  });
});
