import { describe, expect, it } from "vitest";
import {
  addonNames,
  feeParts,
  periodDue,
  statementLines,
} from "../statement-figures";

const month = (figures) => ({
  is_pricing_v2: true,
  passthrough_usage_usd: 0,
  credits_applied: 0,
  addon_fees_usd: 0,
  ...figures,
});
const values = (overview, options) =>
  Object.fromEntries(
    statementLines(overview, options).map((line) => [line.key, line.value]),
  );
const sum = (overview, options) =>
  Math.round(
    statementLines(overview, options).reduce((all, l) => all + l.value, 0) *
      100,
  ) / 100;

const BUSINESS_AND_PACK = month({
  eligible_usage_usd: 100,
  plan_minimum_usd: 150,
  unconsumed_minimum_usd: 50,
  addon_fees_usd: 250,
  platform_fee: 300,
  total_with_platform: 400,
  addons: [
    { key: "security_pack", display_name: "Security Pack", monthly_usd: 250 },
  ],
});

describe("the lines of the statement", () => {
  it("names each fee once: $50 of the commitment and $250 of add-ons, never $300 and $250", () => {
    expect(feeParts(BUSINESS_AND_PACK)).toEqual({
      plan: 50,
      addons: 250,
      contract: 0,
      total: 300,
    });
    expect(values(BUSINESS_AND_PACK)).toEqual({
      eligible: 100,
      commitment: 50,
      addons: 250,
    });
    expect(sum(BUSINESS_AND_PACK)).toBe(400);
    expect(addonNames(BUSINESS_AND_PACK)).toBe("Security Pack ($250.00)");
  });

  it("does not list a full price beside a part of it", () => {
    const partMonth = {
      ...BUSINESS_AND_PACK,
      eligible_usage_usd: 10,
      plan_minimum_usd: 75,
      plan_minimum_prorated: true,
      unconsumed_minimum_usd: 65,
      addon_fees_usd: 125,
      addon_fees_prorated: true,
      platform_fee: 190,
      total_with_platform: 200,
    };
    expect(addonNames(partMonth)).toBe("Security Pack, for part of the month");
    expect(sum(partMonth)).toBe(200);
  });

  it("keeps a platform fee that a reply sends without the add-ons", () => {
    expect(feeParts({ platform_fee: 40, addon_fees_usd: 50 })).toMatchObject({
      plan: 40,
      addons: 50,
      total: 90,
    });
  });

  it.each([
    [
      "Team, $3.30 used",
      {
        eligible_usage_usd: 3.3,
        passthrough_usage_usd: 4.2,
        plan_minimum_usd: 29,
        unconsumed_minimum_usd: 25.7,
        platform_fee: 25.7,
        total_with_platform: 33.2,
      },
    ],
    [
      "$20 of monthly credits",
      {
        eligible_usage_usd: 40,
        net_eligible_usage_usd: 20,
        net_passthrough_usage_usd: 0,
        credits_applied: 20,
        scoped_credits_applied_usd: 20,
        plan_minimum_usd: 29,
        unconsumed_minimum_usd: 9,
        platform_fee: 9,
        total_with_platform: 29,
      },
    ],
    [
      "$50 from the balance",
      {
        eligible_usage_usd: 100,
        net_eligible_usage_usd: 50,
        net_passthrough_usage_usd: 0,
        credits_applied: 50,
        wallet_credits_applied_usd: 50,
        plan_minimum_usd: 29,
        platform_fee: 0,
        total_with_platform: 50,
      },
    ],
    [
      "a contract with older prices",
      {
        eligible_usage_usd: 10,
        usage_at_older_prices_usd: 120,
        plan_minimum_usd: 0,
        platform_fee: 5000,
        custom_contract: { price_in_total_usd: 5000 },
        total_with_platform: 5130,
      },
    ],
  ])("adds up to the total: %s", (_name, figures) => {
    const overview = month(figures);
    expect(sum(overview)).toBe(overview.total_with_platform);
    expect(values(overview)).not.toHaveProperty("other");
  });

  it("shows what it cannot explain instead of hiding it", () => {
    const overview = month({ eligible_usage_usd: 10, total_with_platform: 12 });
    expect(values(overview)).toMatchObject({ other: 2 });
    expect(sum(overview)).toBe(12);
  });
});

describe("a yearly plan, which is paid in advance", () => {
  // [plan, used, a month's commitment, left to pay, covered]
  const CASES = [
    ["Team", 10, 26, 0, 10],
    ["Team", 40, 26, 14, 26],
    ["Business", 100, 135, 0, 100],
  ];
  const yearly = (figures) => month({ billing_interval: "annual", ...figures });

  it.each(CASES)(
    "%s, $%d used: takes the commitment off a total that still counts it",
    (_plan, used, commitment, left, covered) => {
      const overview = yearly({
        eligible_usage_usd: used,
        plan_minimum_usd: commitment,
        unconsumed_minimum_usd: Math.max(0, commitment - used),
        platform_fee: Math.max(0, commitment - used),
        total_with_platform: Math.max(commitment, used),
        projected_total_usd: Math.max(commitment, used) + 5,
      });
      expect(periodDue(overview)).toMatchObject({
        total: left,
        projected: left + 5,
        coveredByYear: covered,
      });
      expect(sum(overview)).toBe(left);
      expect(values(overview)).not.toHaveProperty("commitment");
    },
  );

  it.each(CASES)(
    "%s, $%d used: trusts a total that leaves the prepaid part out",
    (_plan, used, commitment, left, covered) => {
      const overview = yearly({
        eligible_usage_usd: used,
        plan_minimum_usd: commitment,
        prepaid_minimum_usd: commitment,
        prepaid_minimum_covered_usd: covered,
        unconsumed_minimum_usd: 0,
        platform_fee: 0,
        total_with_platform: left,
      });
      expect(periodDue(overview).total).toBe(left);
      expect(sum(overview)).toBe(left);
      // Nor is it taken off twice where the field is missing.
      const { prepaid_minimum_usd: _p, ...unnamed } = overview;
      expect(periodDue(unnamed).total).toBe(left);
    },
  );

  it("reads what the year covers of a range from the server", () => {
    // $10, $40 and $10 used: 10 + 26 + 10 covered, which no sum can tell.
    const overview = yearly({
      eligible_usage_usd: 60,
      plan_minimum_usd: 78,
      prepaid_minimum_usd: 78,
      prepaid_minimum_covered_usd: 46,
      platform_fee: 0,
      total_with_platform: 14,
    });
    expect(values(overview, { oneMonth: false })).toEqual({
      eligible: 60,
      covered: -46,
    });
    expect(sum(overview, { oneMonth: false })).toBe(14);
  });
});
