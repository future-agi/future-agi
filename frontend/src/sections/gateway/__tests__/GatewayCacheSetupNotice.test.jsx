import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CacheStatusView from "../providers/CacheStatusView";
import CacheConfigTab from "../settings/CacheConfigTab";
import { CACHE_SETUP_DOCS_URL } from "../utils/cacheSetup";

vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: null }),
}));

vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: null }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../settings/OrgConfigEditor", () => ({
  default: () => null,
}));

const setupLink = () =>
  screen.queryByRole("link", {
    name: /How to enable the gateway response cache/i,
  });

const expectSetupNotice = () => {
  expect(screen.getByText("cache.enabled: true")).toBeInTheDocument();
  expect(screen.getByText("AGENTCC_CONFIG_PATH")).toBeInTheDocument();
  expect(setupLink()).toHaveAttribute("href", CACHE_SETUP_DOCS_URL);
};

describe("gateway response cache setup notice", () => {
  it("links to the INSTALLATION.md cache section", () => {
    expect(CACHE_SETUP_DOCS_URL).toMatch(
      /\/blob\/dev\/INSTALLATION\.md#gateway-response-cache$/,
    );
  });

  it("Providers > Cache names the config key and links the doc when the gateway cache is off", () => {
    render(
      <CacheStatusView
        config={{
          cache: { enabled: false },
          gateway: { cache_enabled: false },
        }}
        gatewayId="g"
      />,
    );
    expectSetupNotice();
    expect(
      screen.getByText(/the console cannot turn it on/i),
    ).toBeInTheDocument();
    // The old button implied the console could switch the gateway cache on.
    expect(
      screen.queryByRole("button", { name: /^Enable Cache$/ }),
    ).not.toBeInTheDocument();
  });

  it("Providers > Cache shows no setup notice when the gateway cache is on", () => {
    render(
      <CacheStatusView
        config={{ cache: { enabled: true }, gateway: { cache_enabled: true } }}
        gatewayId="g"
      />,
    );
    expect(setupLink()).not.toBeInTheDocument();
  });

  it("Org config > Cache shows the notice when the gateway cache is off", () => {
    render(
      <CacheConfigTab
        cache={{ enabled: true }}
        onChange={vi.fn()}
        gatewayCacheEnabled={false}
      />,
    );
    expectSetupNotice();
  });

  it("Org config > Cache states the requirement when the gateway state is unknown", () => {
    render(<CacheConfigTab cache={{}} onChange={vi.fn()} />);
    expectSetupNotice();
    expect(
      screen.getByText(/works only when the gateway's response cache is on/i),
    ).toBeInTheDocument();
  });

  it("Org config > Cache hides the notice when the gateway cache is on", () => {
    render(
      <CacheConfigTab
        cache={{ enabled: false }}
        onChange={vi.fn()}
        gatewayCacheEnabled
      />,
    );
    expect(setupLink()).not.toBeInTheDocument();
  });
});
