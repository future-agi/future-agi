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
    ["soon", ""],
    [null, ""],
  ])("writes %s as %s", (value, day) => {
    expect(billingDay(value)).toBe(day);
  });
});

describe("shownPreview", () => {
  const changes = (line, plans = PLANS) =>
    shownPreview({ lost_features: [line] }, plans).lost_features[0];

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
    ["Workspaces: 25 -> 1", "Workspaces: 25 -> 1"],
  ])("writes %s as %s", (line, shown) => {
    expect(changes(line)).toBe(shown);
  });

  it("leaves the server's line without a price catalog", () => {
    const line = "Concurrent sandboxes: 5000 -> 25";
    expect(changes(line, {})).toBe(line);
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
    ["a contract", { custom_contract: { active: true } }, null],
    ["a reply without a price list", { pricing_v2: undefined }, null],
  ])("for %s", (_name, changes, after) => {
    expect(limitAfterAddon(data(changes), "security_pack")).toBe(after);
  });

  it("stays within the highest limit there is", () => {
    const reply = data();
    reply.pricing_v2.spend_limits.max_hard_cap_usd = 120;
    expect(limitAfterAddon(reply, "security_pack")).toBe(120);
  });
});
