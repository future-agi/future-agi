import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { GatewayContext } from "../../context/GatewayContext";
import CacheStatusView from "../../providers/CacheStatusView";
import CacheConfigTab from "../CacheConfigTab";

vi.mock("../../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: null }),
}));
vi.mock("../../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: null }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../OrgConfigEditor", () => ({ default: () => null }));

describe("Gateway response cache setup notice and real doc links", () => {
  it("CacheStatusView reflects gateway runtime cache_enabled=false and links to INSTALLATION.md#gateway-response-cache", () => {
    render(
      <CacheStatusView
        gatewayId="default"
        config={{
          cache: { enabled: true, backend: "redis" },
          org_sections_enforced: [],
          gateway: { status: "healthy", cache_enabled: false },
        }}
      />,
    );

    expect(
      screen.getByRole("heading", { name: "Response caching is off" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /This gateway does not run a response cache, so no request is answered from cache/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Open gateway settings" }),
    ).toBeInTheDocument();
  });

  // Django's config read: the org's own cache (off by default) at the top
  // level, the gateway's report under `gateway` (views/gateway.py config()).
  it("CacheStatusView keys the off state off the gateway's report, not the org's cache.enabled", () => {
    render(
      <CacheStatusView
        gatewayId="default"
        config={{
          cache: { enabled: false },
          gateway: {
            status: "healthy",
            cache_enabled: true,
            org_sections_enforced: ["cache"],
          },
        }}
      />,
    );
    expect(screen.queryByText(/does not run a response cache/)).toBeNull();
    expect(screen.queryByText(/off on this gateway/)).toBeNull();
    expect(screen.queryByText("Enforcement unknown")).toBeNull();
    expect(screen.queryByTestId("gateway-cache-setup-notice")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Configure cache" }),
    ).toBeInTheDocument();
  });

  it.each([
    [
      { gateway: { status: "healthy", cache_enabled: false } },
      /off on this gateway/,
    ],
    [
      { gateway: { status: "unreachable" } },
      /works only when the gateway's response cache is on/,
    ],
  ])(
    "CacheStatusView links the enable steps and names the config key: %j",
    (config, lead) => {
      render(
        <GatewayContext.Provider
          value={{ hosted: false, deploymentModeConfirmed: true }}
        >
          <CacheStatusView gatewayId="default" config={config} />
        </GatewayContext.Provider>,
      );
      const notice = screen.getByTestId("gateway-cache-setup-notice");
      expect(notice).toHaveTextContent(lead);
      expect(notice).toHaveTextContent("cache.enabled: true");
      expect(notice).toHaveTextContent("AGENTCC_CONFIG_PATH");
      expect(
        screen.getByRole("link", {
          name: "How to enable the gateway response cache",
        }),
      ).toHaveAttribute(
        "href",
        expect.stringContaining("INSTALLATION.md#gateway-response-cache"),
      );
    },
  );

  it("CacheConfigTab displays the runtime notice conditionally citing cache.enabled and AGENTCC_CONFIG_PATH", () => {
    const { rerender } = render(
      <CacheConfigTab cache={{ enabled: false }} onChange={vi.fn()} />,
    );

    expect(
      screen.getByRole("checkbox", { name: "Enable response cache" }),
    ).not.toBeChecked();
    expect(
      screen.queryByRole("textbox", { name: "Default TTL" }),
    ).not.toBeInTheDocument();

    rerender(
      <CacheConfigTab cache={{ enabled: true }} disabled onChange={vi.fn()} />,
    );
    expect(
      screen.getByRole("checkbox", { name: "Enable response cache" }),
    ).toBeDisabled();
    expect(screen.getByRole("textbox", { name: "Default TTL" })).toBeDisabled();

    rerender(<CacheConfigTab cache={{ enabled: true }} onChange={vi.fn()} />);
    expect(
      screen.getByRole("checkbox", { name: "Enable response cache" }),
    ).toBeEnabled();
    expect(screen.getByRole("textbox", { name: "Default TTL" })).toBeEnabled();
  });
});
