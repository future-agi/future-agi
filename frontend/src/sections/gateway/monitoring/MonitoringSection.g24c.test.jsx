import React, { forwardRef } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { render, screen } from "@testing-library/react";

import MonitoringSection from "./MonitoringSection";

vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid() {
    return <div data-testid="ag-grid" />;
  }),
}));

const state = vi.hoisted(() => ({ providers: undefined, loading: false }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", managedOffered: true }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: {}, isLoading: false }),
  useProviderHealth: () => ({
    data: state.providers,
    isLoading: state.loading,
    error: null,
    refetch: vi.fn(),
  }),
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({
    data: { total_requests: 10 },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}
afterEach(() => {
  window.matchMedia = original;
});

const ui = () =>
  render(
    <HelmetProvider>
      <MemoryRouter>
        <MonitoringSection />
      </MemoryRouter>
    </HelmetProvider>,
  );

describe("Monitoring provider cards (g24c)", () => {
  it("below 640px lists providers as stacked cards with error rate", () => {
    setNarrow(true);
    state.providers = {
      providers: [
        {
          name: "openai",
          display_name: "OpenAI",
          api_format: "openai",
          models: ["a", "b"],
          request_count: 50,
          avg_latency: 120,
          error_rate: 12,
        },
        { name: "anthropic", request_count: 0 },
      ],
    };
    ui();
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    const cards = screen.getAllByTestId("stacked-row-card");
    expect(cards).toHaveLength(2);
    expect(cards[0].textContent).toContain("OpenAI");
    expect(cards[0].textContent).toContain("12.0%");
  });

  it("keeps the grid at desktop width", () => {
    setNarrow(false);
    state.providers = { providers: [{ name: "openai", request_count: 1 }] };
    ui();
    expect(screen.getByTestId("ag-grid")).toBeTruthy();
    expect(screen.queryByTestId("stacked-row-card")).toBeNull();
  });

  it("does not crash while providers are still loading", () => {
    setNarrow(true);
    state.providers = undefined;
    state.loading = true;
    ui();
    expect(screen.queryByTestId("stacked-row-card")).toBeNull();
    state.loading = false;
  });
});
