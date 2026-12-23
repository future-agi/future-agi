import { describe, expect, it } from "vitest";
import { yearlyChangeOffer } from "../yearlyChange";

const offer = (data, rest = {}) =>
  yearlyChangeOffer({
    data: { billing_interval: "monthly", ...data },
    hasYearlyPrice: true,
    isAnnual: true,
    ...rest,
  });

describe("yearlyChangeOffer", () => {
  it("offers the change to a customer who pays by the month", () => {
    expect(offer()).toMatchObject({ canChange: true });
  });

  it("offers nothing while monthly prices are shown or without a yearly price", () => {
    expect(offer({}, { isAnnual: false })).toBeNull();
    expect(offer({}, { hasYearlyPrice: false })).toBeNull();
  });

  it("tells a customer who pays by the year so when monthly prices are shown", () => {
    const data = { billing_interval: "annual" };
    expect(offer(data, { isAnnual: false })).toEqual({
      canChange: false,
      note: "You pay for this plan by the year.",
    });
    expect(offer(data)).toBeNull();
  });

  it("offers nothing when the plan or its period is not known", () => {
    expect(offer({ plan_unavailable: true })).toBeNull();
    expect(offer({ billing_interval: undefined })).toBeNull();
    expect(offer({}, { data: null })).toBeNull();
  });

  it("says why a plan that is set to end cannot be changed", () => {
    expect(offer({ pending_cancel: true })).toEqual({
      canChange: false,
      note: expect.stringContaining("set to end"),
    });
  });
});
