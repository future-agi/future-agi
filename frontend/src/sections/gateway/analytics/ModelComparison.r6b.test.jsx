import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import ModelComparison from "./ModelComparison";

const state = vi.hoisted(() => ({ value: {} }));
vi.mock("ag-grid-react", () => import("../logs/__tests__/fakeAgGrid"));
vi.mock("./hooks/useAnalyticsModels", () => ({
  useAnalyticsModels: () => state.value,
}));

const rows = [
  {
    model: "gpt-4o",
    provider: "openai",
    request_count: 1200,
    total_cost: 3.5,
    avg_latency_ms: 420,
    error_rate: 1.5,
  },
];

const original = window.matchMedia;
beforeEach(() => {
  window.matchMedia = vi.fn((query) => ({
    matches: /max-width:\s*639/.test(query),
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  }));
});
afterEach(() => {
  window.matchMedia = original;
});

const props = {
  start: "2026-11-09T00:00:00.000Z",
  end: "2026-11-10T00:00:00.000Z",
};

describe("Analytics Models at 390 px while loading", () => {
  it("shows card skeletons, not the wide grid, on first load", () => {
    state.value = {
      data: undefined,
      isLoading: true,
      isPlaceholderData: false,
      error: null,
      refetch: vi.fn(),
    };
    render(<ModelComparison {...props} />);
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    expect(screen.getByTestId("stacked-cards-skeleton")).toBeInTheDocument();
  });

  it("shows card skeletons, not the wide grid, while a new range loads", () => {
    state.value = {
      data: { models: rows },
      isLoading: false,
      isPlaceholderData: true,
      isFetching: true,
      error: null,
      refetch: vi.fn(),
    };
    render(<ModelComparison {...props} />);
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    expect(screen.getByTestId("stacked-cards-skeleton")).toBeInTheDocument();
  });
});
