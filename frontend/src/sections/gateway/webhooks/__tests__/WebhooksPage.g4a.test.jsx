import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import WebhookManagementSection from "../WebhookManagementSection";
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "" }),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("../../guardrails/hooks/useGuardrailsOff", () => ({
  useGuardrailsOff: () => false,
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: () => <div data-testid="ag-grid" />,
}));

const state = vi.hoisted(() => ({ isLoading: true, error: null }));
vi.mock("../hooks/useWebhooks", () => ({
  useWebhooks: () => ({
    data: undefined,
    isLoading: state.isLoading,
    error: state.error,
    refetch: vi.fn(),
  }),
  useCreateWebhook: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateWebhook: () => ({ mutate: vi.fn(), isPending: false }),
  useDeleteWebhook: () => ({ mutate: vi.fn(), isPending: false }),
  useTestWebhook: () => ({ mutate: vi.fn(), isPending: false }),
  useWebhookEvents: () => ({
    data: undefined,
    isLoading: true,
    error: null,
    refetch: vi.fn(),
  }),
  useRetryWebhookEvent: () => ({ mutate: vi.fn(), isPending: false }),
}));

function renderPage() {
  window.history.pushState({}, "", "/dashboard/gateway/webhooks");
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <SnackbarProvider>
        <HelmetProvider>
          <Routes>
            <Route
              path="/dashboard/gateway/webhooks"
              element={<WebhookManagementSection />}
            />
          </Routes>
        </HelmetProvider>
      </SnackbarProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
});

describe("Webhooks below 640px before the webhooks arrive", () => {
  it("shows the loading state while the query is pending", () => {
    Object.assign(state, { isLoading: true, error: null });
    expect(() => renderPage()).not.toThrow();
    expect(screen.getByTestId("webhooks-loading")).toBeInTheDocument();
    expect(screen.queryByTestId("stacked-row-card")).not.toBeInTheDocument();
  });

  it("shows the error state when the query failed", () => {
    Object.assign(state, { isLoading: false, error: new Error("boom") });
    expect(() => renderPage()).not.toThrow();
    expect(screen.getByText("Couldn't load your webhooks")).toBeVisible();
  });
});
