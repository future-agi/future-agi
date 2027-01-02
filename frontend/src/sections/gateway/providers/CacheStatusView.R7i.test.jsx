import { SAME_WORDS_NEEDS } from "../settings/sameWords";
// The Providers > Cache card shows what the gateway applies for an org's
// cache: on or off, default TTL, and whether the same words written another way match.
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

const SAME_WORDS = "Match the same words written another way";

// The value next to an InfoLine label (the first line with that label).
function valueOf(label) {
  return screen.getAllByText(label, { selector: "p" })[0].parentElement
    .lastChild.textContent;
}

describe("Providers > Cache card (NG-15)", () => {
  it("shows Enabled, Default TTL, and the same words, and no threshold, backend, max entries, or edge line", () => {
    render(
      <CacheStatusView
        config={{ cache: STORED, org_sections_enforced: ["cache"] }}
        gatewayId="gw-1"
      />,
    );
    expect(valueOf("Enabled")).toBe("Yes");
    expect(valueOf("Default TTL")).toBe("5m");
    // On in the organization is not all of it: the gateway's own file decides too.
    expect(valueOf(SAME_WORDS)).toBe(
      "On. It works only when the gateway's config file turns on cache.semantic too.",
    );
    expect(screen.queryByText(/threshold|semantic cache/i)).toBeNull();
    for (const label of ["L1 Backend", "Max Entries", "Edge Cache"]) {
      expect(screen.queryByText(label)).toBeNull();
    }
    expect(screen.queryByText(/Off on this gateway/)).toBeNull();
    expect(screen.queryByText(/enforcement unknown/i)).toBeNull();
  });

  it.each([
    [{ enabled: true }, "The gateway's own setting"],
    [{ enabled: true, semantic: {} }, "The gateway's own setting"],
    [
      { enabled: true, semantic: { threshold: 0.9 } },
      "The gateway's own setting",
    ],
    [{ enabled: true, semantic: { enabled: false } }, "Off"],
    [{ enabled: true, semantic: { enabled: true } }, `On. ${SAME_WORDS_NEEDS}`],
    [{ enabled: false }, "Off"],
  ])("shows %s as %s", (cache, text) => {
    render(
      <CacheStatusView
        config={{ cache, org_sections_enforced: ["cache"] }}
        gatewayId="gw-1"
      />,
    );
    expect(valueOf(SAME_WORDS)).toBe(text);
    expect(
      screen.getByText("No response was served from cache in the last 7 days."),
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
