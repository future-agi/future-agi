import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import ModelComparison from "./ModelComparison";

vi.mock("ag-grid-react", () => import("../logs/__tests__/fakeAgGrid"));
vi.mock("./hooks/useAnalyticsModels", () => ({
  useAnalyticsModels: () => ({
    data: {
      models: [
        {
          model: "gpt-4o",
          provider: "openai",
          request_count: 1200,
          total_cost: 3.5,
          avg_latency_ms: 420,
          error_rate: 1.5,
        },
      ],
    },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

const original = window.matchMedia;
const media = (narrow) =>
  vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  }));
beforeEach(() => {
  window.matchMedia = media(true);
});
afterEach(() => {
  window.matchMedia = original;
});

describe("Analytics Models at 390 px", () => {
  const props = {
    start: "2026-11-09T00:00:00.000Z",
    end: "2026-11-10T00:00:00.000Z",
  };

  it("stacks each model as a card with a View requests link, no grid", () => {
    render(<ModelComparison {...props} />);
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    const card = screen.getByTestId("stacked-row-card");
    expect(within(card).getByText("gpt-4o")).toBeInTheDocument();
    expect(within(card).getByText(/Requests 1,200/)).toBeInTheDocument();
    expect(
      within(card).getByRole("link", { name: /View requests for gpt-4o/ }),
    ).toBeInTheDocument();
  });

  it("keeps the grid on a wide screen", () => {
    window.matchMedia = media(false);
    render(<ModelComparison {...props} />);
    expect(screen.getByTestId("ag-grid")).toBeInTheDocument();
  });
});
