import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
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

  // The savings estimate is cache hits times the average
  // cost of a request, and an unpriced request is stored at cost 0. With no
  // price for any request it read "$0.00"; with some, it understates.
  it("reads the savings estimate as unknown or a floor when requests had no price", () => {
    const figure = (label) => screen.getByText(label).parentElement;
    overview.data = {
      total_requests: { value: 608, trend: null },
      cache_hit_rate: { value: 42.1, trend: null },
      cache_hits: 256,
      total_cost: { value: "0", trend: null, unpriced_requests: 352 },
    };
    const { unmount } = render(
      <CacheStatusView config={CONFIG} gatewayId="default" />,
    );
    expect(figure("Est. savings").textContent).toBe("Est. savings\u2014");
    // unpriced_requests counts every request of the week, so the note does.
    expect(
      within(figure("Est. savings")).getByTitle(
        "No price found for 352 of 608 requests",
      ),
    ).toBeInTheDocument();
    unmount();

    overview.data = {
      ...overview.data,
      total_cost: { value: "1.2", trend: null, unpriced_requests: 2 },
    };
    render(<CacheStatusView config={CONFIG} gatewayId="default" />);
    // One amount, rounded down so that it stays a floor; the sum stands below.
    expect(figure("Est. savings").textContent).toBe(
      "Est. savings\u2265\u00a0$0.87",
    );
    expect(
      within(figure("Est. savings")).getByTitle(
        "2 of 608 requests had no price found, so this estimate counts only the priced ones.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Est. savings: 256 cache hits \u00d7 $1.20 total cost / 352 requests not served from the cache.",
      ),
    ).toBeInTheDocument();
  });

  // The estimate's two-decimal format rounded a priced
  // floor under a cent to "≥ $0.00", and a small savings to "$0.00", which
  // reads as free. A non-zero amount reads exactly when it rounds to zero.
  it("never reads a non-zero savings estimate as $0.00", () => {
    const figure = (label) => screen.getByText(label).parentElement;
    overview.data = {
      total_requests: 10,
      cache_hits: 1,
      total_cost: { value: "0.036", trend: null, unpriced_requests: 1 },
    };
    const { unmount } = render(
      <CacheStatusView config={CONFIG} gatewayId="default" />,
    );
    expect(figure("Est. savings").textContent).toBe(
      "Est. savings\u2265\u00a0$0.004",
    );
    unmount();

    overview.data = { ...overview.data, total_cost: "0.036" };
    render(<CacheStatusView config={CONFIG} gatewayId="default" />);
    expect(figure("Est. savings").textContent).toBe(
      "Est. savings\u2248\u00a0$0.004",
    );
  });

  // "$0.089664 / 9" is a sum left undone: a reader takes the first amount,
  // eight times what was ever spent.
  it("shows the savings estimate as one amount, with its sum below", () => {
    overview.data = {
      total_requests: 17,
      cache_hits: 8,
      total_cost: "0.011208",
    };
    render(<CacheStatusView config={CONFIG} gatewayId="default" />);
    const figure = screen.getByText("Est. savings").parentElement;
    expect(figure.textContent).toBe("Est. savings\u2248\u00a0$0.01");
    expect(
      screen.getByText(
        "Est. savings: 8 cache hits \u00d7 $0.011208 total cost / 9 requests not served from the cache.",
      ),
    ).toBeInTheDocument();
  });

  // The API gives failed, refused and withheld requests as one share. An answer
  // that a guardrail withheld was paid for, so this share is not taken off: it
  // made the savings too high. The line says only what is known of the requests.
  it.each([
    [
      "30 of 60 answers withheld by a guardrail",
      68,
      8,
      44.12,
      "0.045",
      "0.006",
      60,
    ],
    ["10 cache hits refused by a check", 25, 10, 40, "0.01125", "0.0075", 15],
    ["60 callers that hung up", 76, 4, 0, "0.018", "0.001", 72],
    ["every other request failed", 80, 8, 90, "0.0108", "0.0012", 72],
  ])(
    "divides by the requests that were not served from the cache: %s",
    (_, total, hits, errorRate, cost, shown, divisor) => {
      overview.data = {
        total_requests: total,
        cache_hits: hits,
        error_rate: { value: errorRate, trend: null },
        total_cost: cost,
      };
      render(<CacheStatusView config={CONFIG} gatewayId="default" />);
      expect(screen.getByText("Est. savings").parentElement.textContent).toBe(
        `Est. savings\u2248\u00a0$${shown}`,
      );
      expect(
        screen.getByText(
          `Est. savings: ${hits} cache hits \u00d7 $${cost} total cost / ${divisor} requests not served from the cache.`,
        ),
      ).toBeInTheDocument();
    },
  );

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
