// The Providers > Cache card shows what the gateway applies for an org's
// cache: on or off, default TTL, and opt-in semantic cache toggle/threshold.
// Backend, max entries, and edge settings are never read for an org, so the
// card does not show them. Whether this gateway runs response caching at all
// comes from its own org_sections_enforced (contract K2).
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CacheStatusView from "./CacheStatusView";

vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: {} }),
}));
vi.mock("./hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: null }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../../gateway/settings/OrgConfigEditor", () => ({
  default: () => null,
}));

const STORED = {
  enabled: true,
  default_ttl: "5m",
  backend: "redis",
  max_entries: 5000,
  semantic: { enabled: true, threshold: 0.92, backend: "qdrant" },
  edge: { enabled: true },
};

// The value next to an InfoLine label (the first line with that label).
function valueOf(label) {
  return screen.getAllByText(label, { selector: "p" })[0].parentElement
    .lastChild.textContent;
}

describe("Providers > Cache card (NG-15)", () => {
  it("shows Enabled, Default TTL, and Semantic cache, and no backend, max entries, or edge line", () => {
    render(
      <CacheStatusView
        config={{ cache: STORED, org_sections_enforced: ["cache"] }}
        gatewayId="gw-1"
      />,
    );
    expect(valueOf("Enabled")).toBe("Yes");
    expect(valueOf("Default TTL")).toBe("5m");
    expect(valueOf("Semantic cache")).toBe("On (threshold 0.92)");
    for (const label of ["L1 Backend", "Max Entries", "Edge Cache"]) {
      expect(screen.queryByText(label)).toBeNull();
    }
    expect(screen.queryByText(/Off on this gateway/)).toBeNull();
    expect(screen.queryByText(/enforcement unknown/i)).toBeNull();
  });

  it("shows Semantic cache as Off by default when cache.semantic is omitted", () => {
    render(
      <CacheStatusView
        config={{
          cache: { enabled: true, default_ttl: "5m" },
          org_sections_enforced: ["cache"],
        }}
        gatewayId="gw-1"
      />,
    );
    expect(valueOf("Semantic cache")).toBe("Off");
    expect(
      screen.getByText(
        /Enabled, default TTL, and semantic cache settings apply only where this gateway runs its cache\./,
      ),
    ).toBeInTheDocument();
  });

  it("says caching is off on this gateway when the gateway does not enforce cache", () => {
    render(
      <CacheStatusView
        config={{ cache: STORED, org_sections_enforced: ["budgets"] }}
        gatewayId="gw-1"
      />,
    );
    expect(
      screen.getByRole("heading", { name: "Response caching is off" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Configure cache" }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: "Enable cache" })).toBeNull();
  });

  it("says enforcement is unknown when the gateway does not report it", () => {
    render(<CacheStatusView config={{ cache: STORED }} gatewayId="gw-1" />);
    expect(valueOf("On this gateway")).toBe("Enforcement unknown");
  });
});
