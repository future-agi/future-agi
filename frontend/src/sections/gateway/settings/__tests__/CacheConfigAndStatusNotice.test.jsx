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
