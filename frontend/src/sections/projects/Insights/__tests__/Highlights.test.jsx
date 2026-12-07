import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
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

const renderHighlights = ({ inHub }) =>
  render(
    <ThemeProvider theme={theme}>
      <InsightsHubContext.Provider
        value={{ inHub, projectId: "project-1", setProject: () => {} }}
      >
        <ReportProvider value={report}>
          <Highlights highlights={highlights} />
        </ReportProvider>
      </InsightsHubContext.Provider>
    </ThemeProvider>,
  );

const cards = () => screen.getAllByRole("button", { name: "Open example" });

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

  it("shows every card outside the hub", () => {
    renderHighlights({ inHub: false });
    expect(cards()).toHaveLength(5);
    expect(screen.queryByRole("button", { name: /^Show all/ })).toBeNull();
  });
});
