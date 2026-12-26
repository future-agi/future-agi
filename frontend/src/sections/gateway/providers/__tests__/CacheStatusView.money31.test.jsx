import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CacheStatusView from "../CacheStatusView";

const overview = vi.hoisted(() => ({ data: undefined, isError: false }));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("../../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => overview,
}));
vi.mock("../hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: null }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../../settings/OrgConfigEditor", () => ({ default: () => null }));

function savings(data) {
  overview.data = data;
  render(<CacheStatusView config={{ cache: { enabled: true } }} />);
  return screen.getByText("Est. savings").parentElement.textContent;
}

describe("MONEY31 r2 cache exact savings", () => {
  beforeEach(() => {
    overview.isError = false;
  });

  it.each(["0.1", 0, null, undefined, "", NaN, "unpriced"])(
    "never takes the savings from the cost of other requests (%s)",
    (cost) => {
      expect(
        savings({ total_cost: cost, total_requests: 3, cache_hits: 2 }),
      ).toBe("Est. savings—");
    },
  );

  it.each([null, "", NaN, "unpriced"])(
    "keeps explicitly unknown server savings %s unknown",
    (value) => {
      expect(
        savings({
          total_cost: "1",
          total_requests: 3,
          cache_savings: { value, hits: 2, uncounted_hits: 0 },
        }),
      ).toBe("Est. savings—");
    },
  );

  it.each([
    ["0.1", "$0.10"],
    ["0.2", "$0.20"],
    ["1e-9", "$0.000000001"],
    ["12345678901234567.89", "$12,345,678,901,234,567.89"],
    ["25227.500280", "$25,227.50"],
    ["5.968580", "$5.97"],
    ["0.010000", "$0.01"],
    ["0.009999", "$0.009999"],
    [0, "$0.00"],
    ["0", "$0.00"],
  ])(
    "shows the savings to the cent from one cent up, in full below (%s)",
    (value, expected) => {
      expect(
        savings({
          total_cost: "1",
          total_requests: 3,
          cache_savings: { value, hits: 2, uncounted_hits: 0 },
        }),
      ).toBe(`Est. savings${expected}`);
    },
  );

  it.each([
    [{ value: null, hits: 2, uncounted_hits: 2 }, "—"],
    [{ value: "0.000002", hits: 4, uncounted_hits: 1 }, "≥\u00a0$0.000002"],
    [{ value: "0", hits: 4, uncounted_hits: 1 }, "—"],
    [{ value: "5.968580", hits: 4, uncounted_hits: 1 }, "≥\u00a0$5.96"],
    [{ value: "3027.309", hits: 4, uncounted_hits: 1 }, "≥\u00a0$3,027.30"],
  ])("never says more than is known: %j", (cache_savings, expected) => {
    expect(savings({ total_cost: "1", total_requests: 5, cache_savings })).toBe(
      `Est. savings${expected}`,
    );
  });

  it("keeps failed overview data unknown", () => {
    overview.isError = true;
    expect(
      savings({
        total_cost: "1",
        total_requests: 3,
        cache_savings: { value: "1", hits: 2, uncounted_hits: 0 },
      }),
    ).toBe("Est. savings—");
  });
});
