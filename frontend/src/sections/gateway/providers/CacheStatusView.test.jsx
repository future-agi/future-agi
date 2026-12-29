import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import CacheStatusView from "./CacheStatusView";
import {
  ADMIN_LEVELS,
  NOT_ADMIN_LEVELS,
  expectAdminOnly,
  expectEditable,
} from "../testing/adminOnly";

const overview = vi.hoisted(() => ({ data: undefined, isError: false }));
const org = vi.hoisted(() => ({ level: 8 }));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));

vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => overview,
}));

vi.mock("./hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: null }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));

// The editor stands in as the tab it was asked to open on.
vi.mock("../../gateway/settings/OrgConfigEditor", () => ({
  default: (props) =>
    props.open ? <div>editor open at {String(props.defaultTab)}</div> : null,
}));

const CONFIG = { cache: { enabled: true, defaultTtl: "5m" } };

describe("CacheStatusView", () => {
  beforeEach(() => {
    org.level = 8;
    overview.data = {
      total_requests: 608,
      cache_hit_rate: 42.1,
      cache_hits: 256,
      total_cost: 1.2,
    };
    overview.isError = false;
  });

  it("labels its settings and figures in sentence case, as the other gateway pages", () => {
    render(<CacheStatusView config={CONFIG} gatewayId="default" />);
    for (const label of [
      "Cache configuration",
      "Enabled",
      "Default TTL",
      "Cache performance (last 7 days)",
      "Cache hit rate",
      "Total requests",
      "Cache hits",
      "Est. savings",
    ]) {
      expect(screen.getByText(label)).toBeInTheDocument();
    }
    expect(
      screen.getByRole("button", { name: "Configure cache" }),
    ).toBeInTheDocument();
  });

  // The editor's Cache tab is named by its id, so the tab this opens does
  // not depend on which editor tabs come before it.
  it("opens the org config editor on its Cache tab", () => {
    render(<CacheStatusView config={CONFIG} gatewayId="d" />);
    fireEvent.click(screen.getByRole("button", { name: "Configure cache" }));
    expect(screen.getByText("editor open at cache")).toBeInTheDocument();
  });

  it("offers no cache mutations or figures when the gateway explicitly disables caching", () => {
    render(
      <CacheStatusView config={{ cache: { enabled: false } }} gatewayId="d" />,
    );
    expect(
      screen.getByRole("heading", { name: "Response caching is off" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Enable cache" })).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Configure cache" }),
    ).toBeNull();
    expect(screen.queryByText("Cache hit rate")).toBeNull();
  });

  it("says the week's figures could not be loaded, and claims nothing, when the read fails", () => {
    // A failed read used to read "No response was served from cache in the
    // last 7 days" over Total requests 0.
    overview.data = undefined;
    overview.isError = true;
    render(<CacheStatusView config={CONFIG} gatewayId="default" />);
    expect(
      screen.getByText(
        "The cache figures for the last 7 days could not be loaded.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/No response was served/)).toBeNull();
    const figure = (label) => screen.getByText(label).parentElement.textContent;
    expect(figure("Total requests")).toBe("Total requests\u2014");
    expect(figure("Cache hit rate")).toBe("Cache hit rate\u2014");
    expect(figure("Cache hits")).toBe("Cache hits\u2014");
    expect(figure("Est. savings")).toBe("Est. savings\u2014");
  });

  // Turning the cache on writes the org config: Owner or Admin only. The
  // editor still opens for reading (it gates its own Save & Activate).
  it.each(NOT_ADMIN_LEVELS)(
    "lets %s read the cache settings but not turn the cache on",
    (_who, level) => {
      org.level = level;
      render(
        <CacheStatusView
          config={{ cache: {}, org_sections_enforced: ["cache"] }}
          gatewayId="default"
        />,
      );
      expectAdminOnly(screen.getByRole("button", { name: "Enable cache" }));
      expect(
        screen.getByRole("button", { name: "Configure cache" }),
      ).toBeEnabled();
      expect(
        screen.getByText(
          "Only an organization owner or admin can change the cache.",
        ),
      ).toBeInTheDocument();
    },
  );

  it.each(ADMIN_LEVELS)("lets %s turn the cache on", (_who, level) => {
    org.level = level;
    render(
      <CacheStatusView
        config={{ cache: {}, org_sections_enforced: ["cache"] }}
        gatewayId="d"
      />,
    );
    expectEditable(screen.getByRole("button", { name: "Enable cache" }));
    expect(
      screen.queryByText(
        "Only an organization owner or admin can change the cache.",
      ),
    ).toBeNull();
  });

  // A week with no requests has no hit rate; it read "0.0%".
  it("reads — for the hit rate of a week with no requests", () => {
    overview.data = {
      total_requests: { value: 0, trend: null },
      cache_hit_rate: { value: 0, trend: null },
      total_cost: { value: "0", trend: null },
    };
    render(<CacheStatusView config={CONFIG} gatewayId="default" />);
    const figure = (label) => screen.getByText(label).parentElement.textContent;
    expect(figure("Total requests")).toBe("Total requests0");
    expect(figure("Cache hit rate")).toBe("Cache hit rate\u2014");
    expect(figure("Cache hits")).toBe("Cache hits0");
  });

  // The server adds up what the cached answers cost when they were paid for. The
  // page used to take the average of all other requests: "at least $0.87" for
  // hits whose answers had cost next to nothing.
  const showSavings = (cache_savings) => {
    overview.data = {
      total_requests: { value: 608, trend: null },
      cache_hit_rate: { value: 42.1, trend: null },
      cache_savings,
      total_cost: { value: "1.2", trend: null, unpriced_requests: 2 },
    };
    render(<CacheStatusView config={CONFIG} gatewayId="default" />);
    return screen.getByText("Est. savings").parentElement.textContent;
  };

  it("shows what the cached answers had cost, whatever the other requests cost", () => {
    expect(
      showSavings({ value: "0.001024", hits: 256, uncounted_hits: 0 }),
    ).toBe("Est. savings$0.001024");
    expect(
      screen.getByText(
        "Est. savings is what the cached answers cost when they were paid for.",
      ),
    ).toBeInTheDocument();
    // The exact number of hits, not one worked out from the rounded rate.
    expect(screen.getByText("Cache hits").parentElement.textContent).toBe(
      "Cache hits256",
    );
  });

  it("is a floor when some answers have no paid request, and says how many", () => {
    expect(
      showSavings({ value: "0.0009", hits: 1256, uncounted_hits: 1006 }),
    ).toBe("Est. savings\u2265\u00a0$0.0009");
    expect(
      screen.getByText(
        "Est. savings is what the cached answers cost when they were paid for. It leaves out 1,006 of 1,256 cache hits: no paid request in the logs of the last 7 days matches them.",
      ),
    ).toBeInTheDocument();
  });

  it.each([
    [1, 1, "Est. savings leaves out the only cache hit", "it"],
    [1, 3, "It leaves out 1 of 3 cache hits", "it"],
    [3, 3, "Est. savings leaves out 3 of 3 cache hits", "them"],
  ])("speaks of %s hit left out of %s", (uncounted_hits, hits, says, which) => {
    const value = uncounted_hits < hits ? "0.5" : null;
    showSavings({ value, hits, uncounted_hits });
    expect(
      screen.getByText(new RegExp(`${says}: .* matches ${which}\\.$`)),
    ).toBeInTheDocument();
  });

  // The average of two costs can be more than what the answers had cost, so it
  // is no "at least", also when other hits are left out.
  it.each([0, 5])("says about for an average (%s left out)", (left) => {
    expect(
      showSavings({
        value: "0.480000",
        hits: 4 + left,
        uncounted_hits: left,
        averaged_hits: 4,
      }),
    ).toBe("Est. savings\u2248\u00a0$0.48");
    expect(
      screen.getByText(/^Est. savings is about what .* their average counts\./),
    ).toBeInTheDocument();
  });

  it.each([
    [
      "no answer has a paid request",
      { value: null, hits: 8, uncounted_hits: 8 },
    ],
    ["a server that does not send it", undefined],
  ])("is unknown with %s", (_, cache_savings) => {
    expect(showSavings(cache_savings)).toBe("Est. savings\u2014");
  });

  it("does not say that nothing was served from cache while the figures load", () => {
    overview.data = undefined;
    const { unmount } = render(
      <CacheStatusView config={CONFIG} gatewayId="default" />,
    );
    expect(screen.queryByText(/from cache in the last 7 days/)).toBeNull();
    unmount();

    overview.data = { total_requests: 3, cache_hits: 0, total_cost: "1" };
    render(<CacheStatusView config={CONFIG} gatewayId="default" />);
    expect(
      screen.getByText("No response was served from cache in the last 7 days."),
    ).toBeInTheDocument();
  });

  it("says that streamed answers are never cached, and so Try it is not", () => {
    render(<CacheStatusView config={CONFIG} gatewayId="default" />);
    expect(
      screen.getByText(
        "Only answers that are not streamed are cached. Streamed answers, embeddings and the Responses API always call the model. Try it streams its answers, so it never shows a cached one.",
      ),
    ).toBeInTheDocument();
  });

  it("shows the week's cache figures from the overview read", () => {
    render(<CacheStatusView config={CONFIG} gatewayId="default" />);
    expect(screen.getByText("42.1%")).toBeInTheDocument();
    expect(screen.getByText("608")).toBeInTheDocument();
    expect(screen.getByText("256")).toBeInTheDocument();
    expect(
      screen.getByText(
        "The gateway served 256 responses from cache in the last 7 days.",
      ),
    ).toBeInTheDocument();
  });
});
