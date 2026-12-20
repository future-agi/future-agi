import React from "react";
import { describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider } from "@mui/material/styles";
import { render, screen } from "@testing-library/react";

import AlertsSection from "./AlertsSection";
import { faTestTheme } from "../__tests__/faTheme";

vi.mock("ag-grid-react", () => import("../logs/__tests__/fakeAgGrid"));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useTestAlertChannel: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateAlertChannel: () => ({
    mutate: vi.fn(),
    isPending: false,
    isError: false,
    error: null,
  }),
  useGatewayConfig: () => ({
    data: { alerting: { enabled: true, rules: [], channels: [] } },
    isLoading: false,
    error: null,
  }),
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));

describe("Alerts empty state (g24d, D2)", () => {
  it.each(["rules", "channels"])("%s: one Add channel / action", (tab) => {
    render(
      <HelmetProvider>
        <ThemeProvider theme={faTestTheme("light")}>
          <MemoryRouter
            initialEntries={[`/dashboard/gateway/monitoring/${tab}`]}
          >
            <Routes>
              <Route
                path="/dashboard/gateway/monitoring/:tab"
                element={<AlertsSection tab={tab} />}
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </HelmetProvider>,
    );
    expect(screen.getAllByRole("button", { name: "Add channel" })).toHaveLength(
      1,
    );
  });
});
