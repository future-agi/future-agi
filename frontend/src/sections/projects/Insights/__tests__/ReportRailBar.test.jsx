import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

vi.mock("src/components/iconify", () => ({ default: () => null }));

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
  readQuery: vi.fn(() => new Promise(() => {})),
  endpoints: {
    project: {
      insightsConfigs: () => "/tracer/insights/configs/",
      insightsConfig: (id) => `/tracer/insights/configs/${id}/`,
      insightsRuns: () => "/tracer/insights/runs/",
      insightsRun: (id) => `/tracer/insights/runs/${id}/`,
      insightsRunUnits: (id) => `/tracer/insights/runs/${id}/units/`,
      insightsEstimate: () => "/tracer/insights/estimate/",
    },
  },
}));

import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import ReportRail from "../ReportRail";

const HUB = { inHub: true, projectId: "p1", setProject: () => {} };

// Nine saved categories in slot order: the largest, Billing (44 of 100),
// has the ninth slot, past the bar's colour slots. 20 matched none.
const CATEGORIES = [
  ["c1", "Refunds", 8],
  ["c2", "Order status", 7],
  ["c3", "Sizing", 6],
  ["c4", "Returns", 5],
  ["c5", "Discounts", 4],
  ["c6", "Shipping", 3],
  ["c7", "Gift cards", 2],
  ["c8", "Warranty", 1],
  ["c9", "Billing", 44],
];

const config = {
  id: "cfg-1",
  name: "What people ask",
  unit: "sessions",
  lens: "usage",
  question: "What are people asking for?",
  has_taxonomy: true,
  attributes: [],
  sample_size: 100,
  taxonomy: {
    tops: CATEGORIES.map(([id, name]) => ({ id, name, level: 1 })),
  },
  latest_run: {
    id: "run-1",
    status: "completed",
    stage: "done",
    created_at: "2026-11-20T10:00:00Z",
    finished_at: "2026-11-20T10:05:00Z",
    sample_size: 100,
    analysed_count: 100,
    distribution: [
      ...CATEGORIES.map(([id, name, count]) => ({
        category_id: id,
        name,
        count,
        share: count / 100,
        status: "active",
      })),
      {
        category_id: "u1",
        name: "Other",
        count: 20,
        share: 0.2,
        status: "unmatched",
      },
    ],
  },
};

function renderRail({ hub = false } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const theme = createTheme({ palette: palette("light"), typography });
  const rail = (
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <ReportRail
            configsQuery={{ data: [config], isLoading: false, isError: false }}
            selectedId={config.id}
            onToggle={() => {}}
            onNew={() => {}}
            onOpen={() => {}}
            onRerun={() => {}}
            onDeleted={() => {}}
          />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>
  );
  return render(
    hub ? (
      <InsightsHubContext.Provider value={HUB}>
        {rail}
      </InsightsHubContext.Provider>
    ) : (
      rail
    ),
  );
}

describe("Reports rail card bar", () => {
  it("names the run's largest categories in the hub and keeps Other for what matched none", () => {
    renderRail({ hub: true });
    // Six segments: the four largest, the five smaller as "5 more" (15 of
    // 100), and Other, the 20 that matched no category.
    expect(screen.getByRole("img")).toHaveAttribute(
      "aria-label",
      "Billing 44%, Refunds 8%, Order status 7%, Sizing 6%, 5 more 15%, Other 20%",
    );
  });

  // The menu gives focus back to ⋯ as it closes; a name field opened before
  // that lost focus at once, saved nothing and closed.
  it("keeps the name field open after Rename, with focus in it", async () => {
    renderRail({ hub: true });
    fireEvent.click(
      screen.getByRole("button", { name: `Actions for ${config.name}` }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Rename" }));
    const field = await screen.findByRole("textbox", { name: "Report name" });
    await waitFor(() => expect(field).toHaveFocus());
    // Still there once everything has settled.
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    expect(
      screen.getByRole("textbox", { name: "Report name" }),
    ).toHaveFocus();
    expect(screen.getByRole("textbox", { name: "Report name" })).toHaveValue(
      config.name,
    );
  });

  it("still folds by colour slot on the Observe page", () => {
    renderRail();
    // Billing has no colour slot of its own, so it folds into Other with the
    // smaller categories and the unmatched rows.
    expect(screen.getByRole("img")).toHaveAttribute(
      "aria-label",
      "Refunds 8%, Order status 7%, Sizing 6%, Returns 5%, Discounts 4%, Other 70%",
    );
  });
});
