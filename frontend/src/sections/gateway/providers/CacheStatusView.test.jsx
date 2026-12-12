import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import CacheStatusView from "./CacheStatusView";

vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: null }),
}));

vi.mock("./hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: null }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../../gateway/settings/OrgConfigEditor", () => ({
  default: () => null,
}));

describe("CacheStatusView", () => {
  it("explains how self-hosted operators enable response caching when off", () => {
    render(<CacheStatusView config={{ cache: { enabled: false } }} />);

    expect(
      screen.getByText(/Response caching is off on this gateway/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/cache\.enabled: true/i)).toBeInTheDocument();
    expect(screen.getByText(/AGENTCC_CONFIG_PATH/i)).toBeInTheDocument();
    expect(
      screen.getByText(/INSTALLATION\.md#gateway-response-cache/i),
    ).toBeInTheDocument();
  });

  it("hides the cache-off operator notice when gateway caching is enabled", () => {
    render(
      <CacheStatusView
        config={{
          cache: {
            enabled: true,
            backend: "redis",
            default_ttl: "1h",
            max_entries: 10000,
          },
        }}
      />,
    );

    expect(
      screen.queryByText(/Response caching is off on this gateway/i),
    ).not.toBeInTheDocument();
    expect(screen.getByText("Yes")).toBeInTheDocument();
  });
});
