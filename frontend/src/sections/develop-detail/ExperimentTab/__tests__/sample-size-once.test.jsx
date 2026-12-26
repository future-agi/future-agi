// A small sample is said once, in the cell's hover text, not as an orange
// n=20 tag in every cell; the medal's one legend line sits under the table.
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { withLowSample } from "../withLowSample";
import LeaderboardFooter, { LeaderboardLegend } from "../LeaderboardFooter";

vi.mock("src/sections/common/RecordRuns/NotRecordedLink", () => ({
  default: () => null,
}));
vi.mock("../LivePill", () => ({
  default: () => null,
  useMenuOpen: () => false,
}));
vi.mock("src/sections/experiment-detail/iterate/useQuickTests", () => ({
  default: () => ({ data: [] }),
  QUICK_TESTS_PARAM: "quick",
}));

afterEach(cleanup);

const run = {
  run_id: "r1",
  status: "Completed",
  progress: { done: 20, total: 20 },
  metrics: { aggregates: { x: { avg: 0.5, n: 20 } } },
};
const Cell = () => <span>85.0%</span>;
const Wrapped = withLowSample(Cell);
const theme = createTheme();

describe("low sample marking", () => {
  it("draws no n=20 tag in the cell", () => {
    render(
      <ThemeProvider theme={theme}>
        <Wrapped node={{}} data={run} />
      </ThemeProvider>,
    );
    expect(screen.getByText("85.0%")).toBeInTheDocument();
    expect(screen.queryByText("n=20")).toBeNull();
    expect(screen.queryByTestId("lb-low-sample-tag")).toBeNull();
  });

  it("keeps the sample size in the cell's hover text", () => {
    render(
      <ThemeProvider theme={theme}>
        <Wrapped node={{}} data={run} />
      </ThemeProvider>,
    );
    expect(screen.getByTestId("lb-low-sample")).toHaveAttribute(
      "aria-label",
      "Low sample · n=20",
    );
  });
});

describe("leaderboard legend", () => {
  it("explains the medal and the small-sample hover under the table", () => {
    render(
      <ThemeProvider theme={theme}>
        <LeaderboardLegend />
      </ThemeProvider>,
    );
    const legend = screen.getByTestId("lb-legend");
    expect(legend).toHaveTextContent("best value in each column");
    expect(legend).toHaveTextContent("Hover a number for its sample size");
  });

  it("is not in the footer: it sits under the table", () => {
    const view = {
      runs: [{ run_id: "a", experiment_id: "e" }],
      allRuns: [{ run_id: "a" }],
      query: {},
      datasetId: "d",
    };
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <LeaderboardFooter view={view} />
        </MemoryRouter>
      </ThemeProvider>,
    );
    expect(screen.queryByTestId("lb-legend")).toBeNull();
  });
});
