import React from "react";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { AskHeatmap, AskTimeline } from "../index";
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
});
