import { describe, expect, it } from "vitest";
import { firstYearlyPayment, yearlyChangeOffer } from "../yearlyChange";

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

describe("firstYearlyPayment", () => {
  const day = (next_charge_date, service_period_start = "2026-12-24") =>
    firstYearlyPayment({ next_charge_date, service_period_start });

  it("names the server's day, in every time zone the same one", () => {
    expect(day("2027-01-01")).toBe("January 1, 2027");
    expect(day("2027-12-24")).toBe("December 24, 2027");
  });

  it("does not take today or a day that is over for the next payment", () => {
    expect(day("2026-12-24")).toBeNull();
    expect(day("2026-12-01")).toBeNull();
  });

  it("names no day when the server does not", () => {
    expect(day(null)).toBeNull();
    expect(day("soon")).toBeNull();
    expect(day("2027-13-45")).toBeNull();
    expect(day("2027-01-01", null)).toBeNull();
    expect(firstYearlyPayment(null)).toBeNull();
  });
});
