import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen } from "@testing-library/react";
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
function renderRail({ inHub }) {
  const rail = (
    <ReportRail
      configsQuery={{ isLoading: true, isError: false, data: undefined }}
      onToggle={vi.fn()}
      onNew={vi.fn()}
      onOpen={vi.fn()}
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
