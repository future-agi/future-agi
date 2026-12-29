import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { GatewayContext } from "../context/GatewayContext";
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

const SELF_HOSTED = { hosted: false, deploymentModeConfirmed: true };
const HOSTED = { hosted: true, deploymentModeConfirmed: true };

const renderWithGateway = (ui, gatewayValue = SELF_HOSTED) =>
  render(
    <GatewayContext.Provider value={gatewayValue}>
      {ui}
    </GatewayContext.Provider>,
  );

const setupLink = () =>
  screen.queryByRole("link", {
    name: /How to enable the gateway response cache/i,
  });

const expectSetupNotice = () => {
  expect(screen.getByText("cache.enabled: true")).toBeInTheDocument();
  expect(screen.getByText("AGENTCC_CONFIG_PATH")).toBeInTheDocument();
  expect(setupLink()).toHaveAttribute("href", CACHE_SETUP_DOCS_URL);
};

const expectNoSelfHostedInstructions = () => {
  expect(screen.queryByText(/cache\.enabled: true/)).not.toBeInTheDocument();
  expect(screen.queryByText(/AGENTCC_CONFIG_PATH/)).not.toBeInTheDocument();
  expect(screen.queryByText(/restart the gateway/i)).not.toBeInTheDocument();
  expect(setupLink()).not.toBeInTheDocument();
};

describe("gateway response cache setup notice", () => {
  it("links to the INSTALLATION.md cache section", () => {
    expect(CACHE_SETUP_DOCS_URL).toMatch(
      /\/blob\/dev\/INSTALLATION\.md#gateway-response-cache$/,
    );
  });

  it("Providers > Cache names the config key and links the doc when the gateway cache is off on self-hosted", () => {
    renderWithGateway(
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
    renderWithGateway(
      <CacheStatusView
        config={{ cache: { enabled: true }, gateway: { cache_enabled: true } }}
        gatewayId="g"
      />,
    );
    expect(setupLink()).not.toBeInTheDocument();
  });

  it("Org config > Cache shows the notice when the gateway cache is off on self-hosted", () => {
    renderWithGateway(
      <CacheConfigTab
        cache={{ enabled: true }}
        onChange={vi.fn()}
        gatewayCacheEnabled={false}
      />,
    );
    expectSetupNotice();
  });

  it("Org config > Cache states the requirement when the gateway state is unknown on self-hosted", () => {
    renderWithGateway(<CacheConfigTab cache={{}} onChange={vi.fn()} />);
    expectSetupNotice();
    expect(
      screen.getByText(/works only when the gateway's response cache is on/i),
    ).toBeInTheDocument();
  });

  it("Org config > Cache hides the notice when the gateway cache is on", () => {
    renderWithGateway(
      <CacheConfigTab
        cache={{ enabled: false }}
        onChange={vi.fn()}
        gatewayCacheEnabled
      />,
    );
    expect(setupLink()).not.toBeInTheDocument();
  });

  it("Providers > Cache says response caching is unavailable on Future AGI Cloud without self-hosted steps", () => {
    renderWithGateway(
      <CacheStatusView
        config={{
          cache: { enabled: false },
          gateway: { cache_enabled: false },
        }}
        gatewayId="g"
      />,
      HOSTED,
    );
    const notice = screen.getByTestId("gateway-cache-setup-notice");
    expect(notice).toHaveTextContent(
      /not yet available on Future AGI Cloud/i,
    );
    expectNoSelfHostedInstructions();
  });

  it("Org config > Cache says response caching is unavailable on Future AGI Cloud without self-hosted steps", () => {
    renderWithGateway(
      <CacheConfigTab
        cache={{ enabled: true }}
        onChange={vi.fn()}
        gatewayCacheEnabled={false}
      />,
      HOSTED,
    );
    const notice = screen.getByTestId("gateway-cache-setup-notice");
    expect(notice).toHaveTextContent(
      /not yet available on Future AGI Cloud/i,
    );
    expectNoSelfHostedInstructions();
  });

  it.each([
    ["missing context", null],
    ["unconfirmed self-hosted", { hosted: false, deploymentModeConfirmed: false }],
    ["unconfirmed hosted", { hosted: true, deploymentModeConfirmed: false }],
  ])(
    "claims neither hosted nor self-hosted when deployment type is unknown (%s)",
    (_label, gatewayValue) => {
      const ui = (
        <CacheConfigTab
          cache={{ enabled: true }}
          onChange={vi.fn()}
          gatewayCacheEnabled={false}
        />
      );
      if (gatewayValue === null) {
        render(ui);
      } else {
        renderWithGateway(ui, gatewayValue);
      }
      const notice = screen.getByTestId("gateway-cache-setup-notice");
      expect(notice).toHaveTextContent(/off on this gateway/i);
      expect(notice).not.toHaveTextContent(/Future AGI Cloud/i);
      expect(notice).not.toHaveTextContent(/Self-hosted/i);
      expectNoSelfHostedInstructions();
    },
  );
});
