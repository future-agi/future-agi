import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, fireEvent } from "src/utils/test-utils";

import ConnectorSettingsPage from "../ConnectorSettingsPage";

// OME-1894: /dashboard/gateway/connectors lands on Settings > Connectors, so
// that page must render the Marketplace (and its Connected filter).
const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: vi.fn(), patch: vi.fn() },
  endpoints: {
    falconAI: {
      connectors: "/falcon-ai/mcp-connectors/",
      connector: (id) => `/falcon-ai/mcp-connectors/${id}/`,
      connectorTools: (id) => `/falcon-ai/mcp-connectors/${id}/tools/`,
    },
  },
}));

vi.mock(
  "src/sections/gateway/connectors/components/ConnectorsMarketplace",
  () => ({
    default: () => <div data-testid="connectors-marketplace">Marketplace</div>,
  }),
);

const renderPage = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ConnectorSettingsPage />
    </QueryClientProvider>,
  );

describe("Connector settings — Marketplace tab", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.history.replaceState({}, "", "/dashboard/settings/connectors");
    mocks.get.mockResolvedValue({ data: { results: [] } });
  });

  it("opens the Marketplace from its tab and keeps it in the URL", async () => {
    renderPage();
    fireEvent.click(await screen.findByRole("tab", { name: "Marketplace" }));
    expect(
      await screen.findByTestId("connectors-marketplace"),
    ).toBeInTheDocument();
    expect(window.location.search).toBe("?tab=marketplace");

    fireEvent.click(screen.getByRole("tab", { name: "Your connectors" }));
    expect(
      screen.queryByTestId("connectors-marketplace"),
    ).not.toBeInTheDocument();
  });

  it("lands on the Marketplace for ?tab=marketplace", async () => {
    window.history.replaceState(
      {},
      "",
      "/dashboard/settings/connectors?tab=marketplace",
    );
    renderPage();
    expect(
      await screen.findByTestId("connectors-marketplace"),
    ).toBeInTheDocument();
  });
});
