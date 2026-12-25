import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { render, screen } from "src/utils/test-utils";

import GatewayUsageSplit from "../GatewayUsageSplit";

// While log storage is off the gateway counts requests without who paid for
// them. Their cost is in no billing mode, so the own-key amount leaves them out.

const state = vi.hoisted(() => ({ costs: null }));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  const gw = actual.endpoints.gateway;
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi.fn(async (url) => {
        if (url === gw.managedCreditStatement)
          return {
            data: {
              result: { spend_by_model: [{ spend_usd: "3", count: 2 }] },
            },
          };
        if (url === gw.analyticsCost)
          return {
            data: { result: { group_by: "billing_mode", ...state.costs } },
          };
        throw new Error(`unmocked GET ${url}`);
      }),
    },
  };
});

const OWN = { name: "Own key", total_cost: "1.5" };
const UNKNOWN = { name: "unknown", total_cost: "9" };
const show = async (costs) => {
  state.costs = costs;
  render(<GatewayUsageSplit now={new Date("2026-11-10T12:00:00Z")} />);
  const label = await screen.findByText("Own key");
  return label.parentElement.textContent;
};
const share = () => screen.queryByRole("img", { name: /% of gateway spend/ });

describe("own-key cost with requests that have no stored log", () => {
  beforeEach(() => {
    state.costs = null;
  });

  it("is the whole amount when every request has a log", async () => {
    const text = await show({ breakdown: [OWN], unstored_requests: 0 });
    expect(text).toContain("$1.50");
    expect(text).not.toContain("no stored log");
    expect(share()).toBeInTheDocument();
  });

  it("says how many requests are not in it, and shows no share", async () => {
    const text = await show({
      breakdown: [OWN, UNKNOWN],
      unstored_requests: 1200,
    });
    expect(text).toContain("$1.50");
    expect(text).toContain("1,200 requests have no stored log");
    expect(share()).toBeNull();
  });

  it("is unknown, not zero, when no request has a log", async () => {
    const text = await show({ breakdown: [UNKNOWN], unstored_requests: 1 });
    expect(text).toContain("—");
    expect(text).not.toContain("$");
    expect(text).toContain("1 request has no stored log");
  });

  it("is zero when nothing was sent on own keys", async () => {
    const text = await show({ breakdown: [], unstored_requests: 0 });
    expect(text).toContain("$0.00");
  });
});
