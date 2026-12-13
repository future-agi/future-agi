import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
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
      screen.getByTestId("gateway-cache-runtime-notice"),
    ).toBeInTheDocument();
    const docsLink = screen.getByTestId("gateway-cache-docs-link");
    expect(docsLink).toHaveAttribute(
      "href",
      "https://github.com/future-agi/future-agi/blob/release/2026-12-11/INSTALLATION.md#gateway-response-cache",
    );
  });

  it("CacheConfigTab displays the runtime notice conditionally citing cache.enabled and AGENTCC_CONFIG_PATH", () => {
    const { rerender } = render(
      <CacheConfigTab
        cache={{ enabled: false }}
        gatewayCacheEnabled={false}
        onChange={vi.fn()}
      />,
    );

    expect(
      screen.getByTestId("cache-config-runtime-notice"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("checkbox", { name: /Enable Response Cache/i }),
    ).not.toBeChecked();

    rerender(
      <CacheConfigTab
        cache={{ enabled: true }}
        gatewayCacheEnabled
        onChange={vi.fn()}
      />,
    );
    expect(
      screen.queryByTestId("cache-config-runtime-notice"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("checkbox", { name: /Enable Response Cache/i }),
    ).toBeChecked();
  });
});
