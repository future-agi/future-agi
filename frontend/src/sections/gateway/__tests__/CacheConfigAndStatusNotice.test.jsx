import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import CacheStatusView from "../providers/CacheStatusView";
import CacheConfigTab from "../settings/CacheConfigTab";
import OrgConfigEditor from "../settings/OrgConfigEditor";
import { CACHE_SETUP_DOCS_URL } from "../utils/cacheSetup";

vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: null }),
}));

vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: null }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));

function wrap(ui) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{ui}</QueryClientProvider>;
}

describe("gateway response cache setup notice", () => {
  it("shows cache.enabled, AGENTCC_CONFIG_PATH, and doc link in CacheStatusView when cache is off", () => {
    render(wrap(<CacheStatusView config={{ cache: { enabled: false } }} gatewayId="gw-1" />));

    expect(screen.getByText(/cache\.enabled: true/i)).toBeInTheDocument();
    expect(screen.getByText(/AGENTCC_CONFIG_PATH/)).toBeInTheDocument();
    const link = screen.getByRole("link", {
      name: /How to enable the gateway response cache/i,
    });
    expect(link).toHaveAttribute("href", CACHE_SETUP_DOCS_URL);
    expect(link.getAttribute("href")).toContain(
      "INSTALLATION.md#gateway-response-cache",
    );
  });

  it("shows setup notice in CacheConfigTab when gatewayCacheEnabled is false", () => {
    render(
      wrap(
        <CacheConfigTab
          cache={{ enabled: false }}
          onChange={vi.fn()}
          gatewayCacheEnabled={false}
        />,
      ),
    );

    expect(screen.getByText(/cache\.enabled: true/i)).toBeInTheDocument();
    expect(screen.getByText(/AGENTCC_CONFIG_PATH/)).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /How to enable the gateway response cache/i }),
    ).toHaveAttribute("href", CACHE_SETUP_DOCS_URL);
  });

  it("does not claim gateway cache is off when gatewayCacheEnabled is true and org cache is off", () => {
    render(
      wrap(
        <CacheConfigTab
          cache={{ enabled: false }}
          onChange={vi.fn()}
          gatewayCacheEnabled={true}
        />,
      ),
    );

    expect(screen.queryByText(/AGENTCC_CONFIG_PATH/)).not.toBeInTheDocument();
  });

  it("renders the setup notice inside the real OrgConfigEditor on the Cache tab", () => {
    render(
      wrap(
        <OrgConfigEditor
          open
          onClose={vi.fn()}
          onSave={vi.fn()}
          initialConfig={{ cache: { enabled: false } }}
          defaultTab={3}
          gatewayCacheEnabled={false}
        />,
      ),
    );

    expect(screen.getByText(/AGENTCC_CONFIG_PATH/)).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /How to enable the gateway response cache/i }),
    ).toHaveAttribute("href", CACHE_SETUP_DOCS_URL);
  });
});
