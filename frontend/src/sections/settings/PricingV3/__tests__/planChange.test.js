import { describe, expect, it } from "vitest";
import { limitAfterAddon } from "../newSpendLimit";
import { billingDay, shownPreview } from "../planChange";

// Made-up plans: a base limit, and a burst of 2.5 times of it.
const PLANS = {
  developer: { sandbox_concurrency: 4, sandbox_elastic_concurrency: 4 },
  team: { sandbox_concurrency: 10, sandbox_elastic_concurrency: 25 },
  business: { sandbox_concurrency: 2000, sandbox_elastic_concurrency: 5000 },
  // Only sold by contract, without a number.
  enterprise: { sandbox_concurrency: null },
};

describe("billingDay", () => {
  it.each([
    ["2027-01-01", "Jan 1, 2027"],
    ["2027-01-01T00:00:00+00:00", "Jan 1, 2027"],
    [Date.UTC(2027, 10, 1) / 1000, "Nov 1, 2027"],
    // Without a zone it is UTC, wherever the reader is.
    ["2027-01-01T00:00:00", "Jan 1, 2027"],
    ["2027-01-01 00:00:00.123456", "Jan 1, 2027"],
    ["2027-01-01T00:00:00Z", "Jan 1, 2027"],
    ["2027-01-01T02:00:00+05:30", "Dec 31, 2026"],
    ["soon", ""],
    ["1", ""],
    ["Jan 1, 2027", ""],
    ["2027-99-99", ""],
    ["", ""],
    [0, ""],
    [-1, ""],
    [NaN, ""],
    [Infinity, ""],
    [null, ""],
    [undefined, ""],
  ])("writes %s as '%s'", (value, day) => {
    expect(billingDay(value)).toBe(day);
  });
});

describe("shownPreview", () => {
  const changes = (line, plans = PLANS, preview = {}) =>
    shownPreview({ ...preview, lost_features: [line] }, plans).lost_features[0];

  it.each([
    [
      "Concurrent sandboxes: 5000 -> 25",
      "Concurrent sandboxes: 2,000 (burst 5,000) -> 10 (burst 25)",
    ],
    [
      "Concurrent sandboxes: 5000 -> 4",
      "Concurrent sandboxes: 2,000 (burst 5,000) -> 4",
    ],
    // The server names the lower number itself one day.
    ["Concurrent sandboxes: 2000 -> 10", "Concurrent sandboxes: 2000 -> 10"],
    [
      "Concurrent sandboxes: Unlimited -> 25",
      "Concurrent sandboxes: Unlimited -> 10 (burst 25)",
    ],
    [
      "Concurrent sandboxes: 5,000 -> 25",
      "Concurrent sandboxes: 2,000 (burst 5,000) -> 10 (burst 25)",
    ],
    // Or both.
    [
      "Concurrent sandboxes: 2000 (burst 5000) -> 10 (burst 25)",
      "Concurrent sandboxes: 2000 (burst 5000) -> 10 (burst 25)",
    ],
    ["Workspaces: 25 -> 1", "Workspaces: 25 -> 1"],
  ])("writes %s as %s", (line, shown) => {
    expect(changes(line)).toBe(shown);
  });

  it("leaves the server's line without a price catalog", () => {
    const line = "Concurrent sandboxes: 5000 -> 25";
    expect(changes(line, {})).toBe(line);
  });

  it.each([
    // 25 is the limit of `large` and the burst of the two others.
    ["large", "small", "25 -> 10 (burst 25)"],
    ["middle", "large", "20 (burst 25) -> 25"],
    // An old plan is not in the catalog.
    ["old", "middle", "10 (burst 25) -> 20 (burst 25)"],
  ])("reads the numbers by the plans, from %s to %s", (now, then, shown) => {
    const plans = {
      small: { sandbox_concurrency: 10, sandbox_elastic_concurrency: 25 },
      middle: { sandbox_concurrency: 20, sandbox_elastic_concurrency: 25 },
      large: { sandbox_concurrency: 25, sandbox_elastic_concurrency: 60 },
    };
    expect(
      changes("Concurrent sandboxes: 25 -> 25", plans, {
        current_plan: now,
        target_plan: then,
      }),
    ).toBe(`Concurrent sandboxes: ${shown}`);
  });

  it("writes every date of the preview, and keeps what is no date", () => {
    expect(
      shownPreview(
        {
          effective_date: "2027-01-01",
          next_renewal_date: null,
          service_period_start: "2026-12-01",
          service_period_end: "at period end",
          recurring_usd: 7,
          removed_addons: [{ addon: "x", effective_date: "2027-02-01" }],
        },
        PLANS,
      ),
    ).toEqual({
      effective_date: "Jan 1, 2027",
      next_renewal_date: null,
      service_period_start: "Dec 1, 2026",
      service_period_end: "at period end",
      recurring_usd: 7,
      removed_addons: [{ addon: "x", effective_date: "Feb 1, 2027" }],
    });
    expect(shownPreview(null, PLANS)).toBeNull();
  });
});

describe("limitAfterAddon", () => {
  // Made-up prices.
  const data = (changes = {}) => ({
    plan_v2: "business",
    hard_cap_usd: 90,
    security_pack_enabled: false,
    burst_packs: 0,
    pricing_v2: {
      plans: [
        { key: "developer", default_hard_cap_usd: null },
        { key: "team", default_hard_cap_usd: 30 },
        { key: "business", default_hard_cap_usd: 90 },
      ],
      addons: [
        { key: "security_pack", monthly_usd: 50 },
        { key: "sandbox_burst", monthly_usd: 40 },
      ],
      spend_limits: { max_hard_cap_usd: 1000 },
    },
    ...changes,
  });

  it.each([
    ["the plan's default", {}, 140],
    ["the default of another plan", { hard_cap_usd: 30 }, 140],
    [
      "a default with an add-on in it",
      { hard_cap_usd: 130, burst_packs: 1 },
      180,
    ],
    ["the customer's own limit", { hard_cap_usd: 100 }, null],
    ["no limit", { hard_cap_usd: null }, null],
    ["a limit that is there already", { hard_cap_usd: 140 }, null],
    ["a plan without a default", { plan_v2: "developer" }, null],
    ["a reply without a price list", { pricing_v2: undefined }, null],
  ])("for %s", (_name, changes, after) => {
    expect(limitAfterAddon(data(changes), "security_pack")).toBe(after);
  });

  it.each([
    ["sandbox_burst", 130],
    ["dedicated_warm_pool", 130],
    ["concurrency_burst_pack", 130],
    ["warm_pools", 130],
    // The old add-ons are not in the catalog, and change no limit.
    ["boost", null],
    ["scale", null],
    ["enterprise", null],
  ])("for the add-on %s", (addon, after) => {
    expect(limitAfterAddon(data(), addon)).toBe(after);
    // The limit of a higher plan must not look lowered.
    expect(
      limitAfterAddon(data({ plan_v2: "team", hard_cap_usd: 90 }), addon),
    ).toBe(after && 70);
  });

  it("says nothing under a contract", () => {
    expect(
      limitAfterAddon(data(), "security_pack", { hasContract: true }),
    ).toBeNull();
  });

  it("stays within the highest limit there is", () => {
    const reply = data();
    reply.pricing_v2.spend_limits.max_hard_cap_usd = 120;
    expect(limitAfterAddon(reply, "security_pack")).toBe(120);
  });
});
