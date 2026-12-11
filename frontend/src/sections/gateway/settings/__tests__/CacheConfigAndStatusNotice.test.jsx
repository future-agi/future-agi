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
    expect(notice).toHaveTextContent("GATEWAY_CACHE_ENABLED=true");
    expect(notice).toHaveTextContent("REDIS_URL");
    const link = screen.getByTestId("gateway-cache-docs-link");
    expect(link).toHaveAttribute("href", CACHE_SETUP_DOCS_URL);
    expect(link.getAttribute("href")).toContain(
      "INSTALLATION.md#gateway-response-cache",
    );
  });

  it("CacheConfigTab displays the same runtime notice, config keys, and clickable documentation link", () => {
    render(<CacheConfigTab cache={{ enabled: false }} onChange={vi.fn()} />);

    const notice = screen.getByTestId("cache-config-runtime-notice");
    expect(notice).toHaveTextContent("GATEWAY_CACHE_ENABLED=true");
    expect(notice).toHaveTextContent("REDIS_URL");
    const link = screen.getByTestId("cache-config-docs-link");
    expect(link).toHaveAttribute("href", CACHE_SETUP_DOCS_URL);
    expect(link.getAttribute("href")).toContain(
      "INSTALLATION.md#gateway-response-cache",
    );
  });
});
