import React, { forwardRef } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { paths } from "src/routes/paths";

import MonitoringSection from "./MonitoringSection";

vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid() {
    return <div data-testid="ag-grid" />;
  }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", managedOffered: false }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: null }),
  useProviderHealth: () => ({
    data: { providers: [] },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({
    data: { total_requests: 0 },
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

function Where() {
  return <output aria-label="Current path">{useLocation().pathname}</output>;
}

const ui = () =>
  render(
    <HelmetProvider>
      <MemoryRouter initialEntries={["/dashboard/gateway/monitoring"]}>
        <Where />
        <Routes>
          <Route
            path="/dashboard/gateway/monitoring"
            element={<MonitoringSection />}
          />
          <Route path="*" element={null} />
        </Routes>
      </MemoryRouter>
    </HelmetProvider>,
  );

describe("Monitoring with no providers", () => {
  it.each([false, true])(
    "offers one action that opens the Providers page (narrow: %s)",
    async (narrow) => {
      setNarrow(narrow);
      const user = userEvent.setup();
      ui();
      expect(screen.getByText("No providers yet")).toBeInTheDocument();
      const action = screen.getByRole("button", { name: "Open Providers" });
      await user.click(action);
      expect(screen.getByLabelText("Current path")).toHaveTextContent(
        paths.dashboard.gateway.providers,
      );
    },
  );
});
