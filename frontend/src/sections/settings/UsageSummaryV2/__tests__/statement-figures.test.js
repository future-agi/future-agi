import { describe, expect, it } from "vitest";
import {
  addonNames,
  commitmentName,
  commitmentText,
  feeParts,
  periodDue,
  statementLines,
  yearlyFeeText,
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

  // An add-on bought in a plan's first, short month.
  it("keeps the plan and the add-on apart in a part of a month", () => {
    const overview = {
      ...BUSINESS_AND_PACK,
      eligible_usage_usd: 0,
      plan_minimum_usd: 12.04,
      plan_minimum_prorated: true,
      unconsumed_minimum_usd: 12.04,
      addon_fees_usd: 20.07,
      addon_fees_prorated: true,
      platform_fee: 32.11,
      total_with_platform: 32.11,
    };
    expect(feeParts(overview)).toEqual({
      plan: 12.04,
      addons: 20.07,
      contract: 0,
      total: 32.11,
    });
    expect(sum(overview)).toBe(32.11);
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

describe("a plan that began within the month", () => {
  const STARTED_LATE = {
    period: "2026-12",
    plan_minimum_usd: 12.04,
    plan_minimum_list_usd: 150,
    plan_minimum_prorated: true,
    eligible_usage_usd: 1.22,
  };

  it("says that the amount is for a part of the month, and names the whole", () => {
    expect(commitmentText(STARTED_LATE)).toBe(
      "Your plan includes $12.04 of platform usage for this part of December (a full month includes $150.00). $1.22 used so far.",
    );
    expect(commitmentName(STARTED_LATE)).toBe(
      "$12.04 commitment for this part of December",
    );
  });

  it("names no whole amount that it was not sent, and no month it cannot read", () => {
    expect(
      commitmentText({
        ...STARTED_LATE,
        period: undefined,
        plan_minimum_list_usd: undefined,
      }),
    ).toBe(
      "Your plan includes $12.04 of platform usage for this part of the month. $1.22 used so far.",
    );
  });

  it("says nothing of a part in a full month", () => {
    const fullMonth = {
      ...STARTED_LATE,
      plan_minimum_usd: 150,
      plan_minimum_prorated: false,
    };
    expect(commitmentText(fullMonth)).toBe(
      "Your plan includes $150.00 of platform usage a month. $1.22 used so far.",
    );
    expect(commitmentName(fullMonth)).toBe("$150.00 monthly commitment");
  });
});

describe("whether the yearly fee was charged", () => {
  const YEARLY = month({
    billing_interval: "annual",
    period: "2026-12",
    eligible_usage_usd: 1,
    plan_minimum_usd: 1.68,
    plan_minimum_prorated: true,
    prepaid_minimum_usd: 1.68,
    platform_fee: 0,
    total_with_platform: 0,
  });
  const PAID = "Your yearly plan is already paid";
  const payment = { date: "2027-01-01", amount_usd: 312 };
  const coveredNote = (overview, options) =>
    statementLines(overview, options).find((line) => line.key === "covered")
      .note;

  it.each([
    [undefined, undefined, PAID],
    [null, null, ""],
    [null, payment, ""],
    [true, null, PAID],
    [false, payment, "Your first yearly payment of $312.00 is due Jan 1, 2027"],
    [false, null, ""],
    [false, undefined, ""],
    [false, { ...payment, date: null }, ""],
  ])("%s with %o reads %s", (paid, first, text) => {
    expect(
      yearlyFeeText({
        ...YEARLY,
        yearly_fee_paid: paid,
        first_yearly_payment: first,
      }),
    ).toBe(text);
  });

  it.each([
    [null],
    [undefined],
    [{}],
    [{ billing_interval: "monthly", plan_minimum_usd: 26 }],
  ])("says nothing of a year for %o", (overview) => {
    expect(yearlyFeeText(overview)).toBe("");
  });

  it.each([false, null])("calls no usage paid for %s", (paid) => {
    const due = { ...YEARLY, yearly_fee_paid: paid };
    expect(coveredNote(due)).toBe(
      "Your plan includes $1.68 of platform usage for this part of December",
    );
    expect(coveredNote(due, { oneMonth: false })).toBeUndefined();
    expect(coveredNote(YEARLY)).toBe(
      "Already paid: $1.68 of platform usage for this part of December",
    );
  });
});
