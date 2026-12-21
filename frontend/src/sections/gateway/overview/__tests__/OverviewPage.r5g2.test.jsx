import React, { forwardRef } from "react";
import { HelmetProvider } from "react-helmet-async";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import GatewayOverviewPage from "../GatewayOverviewPage";

// An organization on Future AGI credits with no own
// provider sees step 1 done, so the Endpoint card's First request must offer
// the credit-eligible chat models instead of asking for a provider.

vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid(_props, _ref) {
    return <div data-testid="ag-grid" />;
  }),
}));

const state = vi.hoisted(() => ({
  providers: [],
  managedStatus: { data: undefined },
  catalog: { data: undefined },
  keys: [],
  orgLevel: 8,
}));

const http = vi.hoisted(() => ({ post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, post: http.post } };
});
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: state.orgLevel }),
}));
vi.mock("../../models/hooks/useManagedModels", () => ({
  useManagedModelsStatus: () => state.managedStatus,
  useManagedCatalog: () => state.catalog,
}));

// R-LIT synthetic: a visibly fake public gateway URL (RFC 2606 .test host).
const PUBLIC_URL = "https://gateway.example.test/v1";
// The gateway serves Try it, so Try a model is offered as a link.
const GATEWAY = {
  id: "default",
  name: "Gateway",
  baseUrl: PUBLIC_URL,
  status: "healthy",
  delegatedPlaygroundAvailable: true,
};

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gateway: GATEWAY,
    gatewayId: GATEWAY.id,
    hosted: true,
    deploymentModeConfirmed: true,
    retryDeploymentMode: vi.fn(),
    isLoading: false,
    error: null,
    refreshGateways: vi.fn(),
  }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: null, isLoading: false }),
  useProviderHealth: () => ({
    data: { providers: state.providers },
    isLoading: false,
  }),
}));
vi.mock("../../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: null, isLoading: false }),
}));
vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: state.keys, isLoading: false }),
}));
vi.mock("../../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: null, isLoading: false }),
}));
vi.mock("../../onboarding/useRequestCount", () => ({
  useRequestCount: () => ({ data: 0, isLoading: false }),
}));

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <HelmetProvider>
        <GatewayOverviewPage />
      </HelmetProvider>
    </QueryClientProvider>,
  );
}

const original = window.matchMedia;
beforeEach(() => {
  state.providers = [
    {
      id: "openai",
      name: "openai",
      display_name: "OpenAI",
      pushed: true,
      status: "healthy",
      models: ["gpt-4o", "gpt-4o-mini"],
      request_count: 391,
      avg_latency: 33.22,
      error_rate: 11,
    },
  ];
  state.keys = [{ id: "k1", status: "active" }];
  state.managedStatus = { data: undefined };
  state.catalog = { data: undefined };
});
afterEach(() => {
  window.matchMedia = original;
});

describe("overview providers below 640px (r5g2)", () => {
  it("renders stacked cards with the numbers and no grid", () => {
    window.matchMedia = vi.fn((query) => ({
      matches: /max-width:\s*639/.test(query),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
    renderPage();
    const cards = screen.getAllByTestId("stacked-row-card");
    const card = cards.find((c) => within(c).queryByText("OpenAI"));
    expect(card).toBeTruthy();
    expect(card).toHaveTextContent("2 models");
    expect(card).toHaveTextContent("391 requests (24h)");
    expect(card).toHaveTextContent("Error rate 11.0%");
    expect(card).toHaveTextContent("Avg latency 33 ms");
  });
});
