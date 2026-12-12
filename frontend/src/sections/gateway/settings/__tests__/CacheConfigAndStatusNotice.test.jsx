import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CacheStatusView, {
  CACHE_SETUP_DOCS_URL,
} from "../../providers/CacheStatusView";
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
          gateway: { status: "healthy", cache_enabled: false },
        }}
      />,
    );

    expect(screen.getByText("Disabled on gateway runtime")).toBeInTheDocument();
    const notice = screen.getByTestId("gateway-cache-runtime-notice");
    expect(notice).toHaveTextContent("cache.enabled");
    expect(notice).toHaveTextContent("AGENTCC_CONFIG_PATH");
    expect(notice).not.toHaveTextContent("GATEWAY_CACHE_ENABLED");
    expect(notice).not.toHaveTextContent("REDIS_URL");
    const link = screen.getByTestId("gateway-cache-docs-link");
    expect(link).toHaveAttribute("href", CACHE_SETUP_DOCS_URL);
    expect(link.getAttribute("href")).toContain(
      "INSTALLATION.md#gateway-response-cache",
    );
  });

  it("CacheConfigTab displays the runtime notice conditionally citing cache.enabled and AGENTCC_CONFIG_PATH", () => {
    const { rerender } = render(
      <CacheConfigTab cache={{ enabled: false }} onChange={vi.fn()} />,
    );

    const notice = screen.getByTestId("cache-config-runtime-notice");
    expect(notice).toHaveTextContent("cache.enabled");
    expect(notice).toHaveTextContent("AGENTCC_CONFIG_PATH");
    expect(notice).not.toHaveTextContent("GATEWAY_CACHE_ENABLED");
    expect(notice).not.toHaveTextContent("REDIS_URL");
    const link = screen.getByTestId("cache-config-docs-link");
    expect(link).toHaveAttribute("href", CACHE_SETUP_DOCS_URL);
    expect(link.getAttribute("href")).toContain(
      "INSTALLATION.md#gateway-response-cache",
    );

    // Gated off when gateway runtime cache is enabled even if org cache.enabled is false
    rerender(
      <CacheConfigTab
        cache={{ enabled: false }}
        gatewayCacheEnabled
        onChange={vi.fn()}
      />,
    );
    expect(screen.queryByTestId("cache-config-runtime-notice")).toBeNull();

    // Gated off when cache is enabled and gateway runtime supports cache
    rerender(
      <CacheConfigTab
        cache={{ enabled: true }}
        gatewayCacheEnabled
        onChange={vi.fn()}
      />,
    );
    expect(screen.queryByTestId("cache-config-runtime-notice")).toBeNull();

    // Still shown when gateway runtime explicitly reports cache_enabled=false
    rerender(
      <CacheConfigTab
        cache={{ enabled: true }}
        gatewayCacheEnabled={false}
        onChange={vi.fn()}
      />,
    );
    expect(
      screen.getByTestId("cache-config-runtime-notice"),
    ).toBeInTheDocument();
  });
});
