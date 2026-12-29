import React from "react";
import { describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import Highlights from "../Highlights";
import { ReportProvider } from "../reportContext";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../insightsApi", () => ({ useRunUnit: vi.fn(() => ({})) }));

const theme = createTheme({ palette: palette("light"), typography });

const highlights = [1, 2, 3, 4, 5].map((n) => ({
  ref: n,
  unit_id: `u${n}`,
  title: `Example title ${n}`,
  quote: `Quote ${n}`,
}));

const report = {
  runId: "run-1",
  categoriesById: new Map(),
  refIndex: new Map(highlights.map((h) => [h.ref, { unitId: h.unit_id }])),
  previews: new Map(),
  colorOf: () => "gray",
  openCategory: () => {},
  openExample: () => {},
};

const tree = ({ inHub, runId = "run-1" }) => (
  <ThemeProvider theme={theme}>
    <InsightsHubContext.Provider
      value={{ inHub, projectId: "project-1", setProject: () => {} }}
    >
      <ReportProvider value={{ ...report, runId }}>
        <Highlights highlights={highlights} />
      </ReportProvider>
    </InsightsHubContext.Provider>
  </ThemeProvider>
);

const renderHighlights = (props) => render(tree(props));

// In the hub a card is named for its example ("Open example: <title>"); a
// citation chip is "Open example <n>".
const cards = () =>
  screen.getAllByRole("button", { name: /^Open example(: .+)?$/ });

describe("Highlights", () => {
  it("shows 3 cards in the hub, with Show all N and Show 3", () => {
    renderHighlights({ inHub: true });
    expect(cards()).toHaveLength(3);
    expect(screen.getByText("Example title 3")).toBeInTheDocument();
    expect(screen.queryByText("Example title 4")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Show all 5" }));
    expect(cards()).toHaveLength(5);
    expect(screen.getByText("Example title 5")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Show 3" }));
    expect(cards()).toHaveLength(3);
  });

  it("offers to reopen as many cards as it will show", () => {
    // The hub's Highlights section has no collapse toggle (its heading and
    // Show all / Show 3 replace it); outside the hub every card shows, and
    // the toggle offers to reopen all of them.
    renderHighlights({ inHub: false });
    const section = () =>
      screen.getByRole("button", { name: /highlighted examples$/ });
    fireEvent.click(section());
    expect(section()).toHaveTextContent("Show 5 highlighted examples");
    fireEvent.click(section());
    expect(cards()).toHaveLength(5);

    cleanup();
    renderHighlights({ inHub: true });
    expect(
      screen.queryByRole("button", { name: /highlighted examples$/ }),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show all 5" }));
    expect(cards()).toHaveLength(5);
  });

  it("starts another run at 3 cards after Show all", () => {
    const { rerender } = renderHighlights({ inHub: true, runId: "run-1" });
    fireEvent.click(screen.getByRole("button", { name: "Show all 5" }));
    expect(cards()).toHaveLength(5);

    rerender(tree({ inHub: true, runId: "run-2" }));
    expect(cards()).toHaveLength(3);
    expect(screen.getByRole("button", { name: "Show all 5" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
  });

  it("shows every card outside the hub", () => {
    renderHighlights({ inHub: false });
    expect(cards()).toHaveLength(5);
    expect(screen.queryByRole("button", { name: /^Show all/ })).toBeNull();
  });
});
