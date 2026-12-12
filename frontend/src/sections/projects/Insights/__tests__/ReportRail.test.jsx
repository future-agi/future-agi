import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen } from "@testing-library/react";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  readQuery: vi.fn(),
  endpoints: { project: {} },
}));

import ReportRail from "../ReportRail";

const theme = createTheme({ palette: palette("light"), typography });

// The rail while its reports load: its heading over the skeletons.
function renderRail({ inHub, configs, onOpen = vi.fn(), selectedId }) {
  const rail = (
    <ReportRail
      configsQuery={{ isLoading: !configs, isError: false, data: configs }}
      selectedId={selectedId}
      onToggle={vi.fn()}
      onNew={vi.fn()}
      onOpen={onOpen}
      onRerun={vi.fn()}
      onDeleted={vi.fn()}
    />
  );
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={theme}>
        {inHub ? (
          <InsightsHubContext.Provider
            value={{ inHub: true, projectId: "p1", setProject: vi.fn() }}
          >
            {rail}
          </InsightsHubContext.Provider>
        ) : (
          rail
        )}
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("ReportRail heading", () => {
  it("reads Reports inside the Insights hub, where the tab is Reports", () => {
    renderRail({ inHub: true });
    expect(
      screen.getByRole("heading", { level: 1, name: "Reports" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("heading", { level: 1, name: "Insights" }),
    ).toBeNull();
  });

  it("stays Insights on the Observe page", () => {
    renderRail({ inHub: false });
    expect(
      screen.getByRole("heading", { level: 1, name: "Insights" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("heading", { level: 1, name: "Reports" }),
    ).toBeNull();
  });
});

describe("Report history in the hub", () => {
  const configs = Array.from({ length: 85 }, (_, index) => ({
    id: String(index),
    unit: "sessions",
    name: `Report ${index}`,
    question: index === 57 ? "Where do refunds fail?" : "What changed?",
    lens: "usage",
  }));

  it("bounds initial cards, keeps the deep-linked report and searches all questions", () => {
    const onOpen = vi.fn();
    renderRail({ inHub: true, configs, selectedId: "78", onOpen });
    const cards = () => screen.getAllByRole("link", { name: /^Open report/ });
    expect(cards()).toHaveLength(21);
    expect(
      screen.getByRole("link", { name: "Open report Report 78" }),
    ).toHaveAttribute("aria-current", "page");
    fireEvent.click(screen.getByRole("button", { name: "Show more reports" }));
    expect(cards()).toHaveLength(41);
    const search = screen.getByRole("searchbox", { name: "Search reports" });
    fireEvent.change(search, { target: { value: "  REFUNDS  " } });
    expect(cards()).toHaveLength(1);
    fireEvent.click(
      screen.getByRole("link", { name: "Open report Report 57" }),
    );
    expect(onOpen).toHaveBeenCalledWith("57");
    fireEvent.change(search, { target: { value: "unrelated" } });
    expect(screen.getByText("No reports found")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Clear search" }));
    expect(cards()).toHaveLength(21);
  });
});
