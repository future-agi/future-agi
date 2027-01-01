import { describe, expect, it } from "vitest";
import {
  CREDIT_LIMIT_NOT_A_NUMBER_ERROR,
  CREDIT_LIMIT_TOO_LARGE_ERROR,
  CREDIT_LIMIT_TOO_MANY_DECIMALS_ERROR,
  CREDIT_LIMIT_TOO_SMALL_ERROR,
  MAX_RUN_CREDITS,
  SIMULATION_CREDIT_RATE_LABEL,
  SIMULATION_CREDIT_USD,
  creditLimitInputValue,
  creditsFromCents,
  formatCreditLimit,
  formatCreditTotal,
  formatRunCredits,
  formatRunCreditsUsd,
  formatRunCreditsWithUnit,
  parseCreditLimitInput,
  parseCredits,
} from "../runCost";

// The backend charges simulation runs and enforces their limits at one US
// dollar per credit (simulate/services/harness_usage.py); the screen must say
// the same dollars for the same credits.
describe("the simulation credit unit", () => {
  it("is one US dollar per credit", () => {
    expect(SIMULATION_CREDIT_USD).toBe(1);
    expect(SIMULATION_CREDIT_RATE_LABEL).toBe("$1/credit");
  });

  it("shows a credit amount as the same number of dollars", () => {
    expect(formatRunCreditsUsd(130)).toBe("$130.00");
    expect(formatRunCreditsUsd(1)).toBe("$1.00");
    expect(formatRunCreditsUsd(5000)).toBe("$5,000.00");
    expect(formatRunCreditsUsd(0.25)).toBe("$0.25");
  });

  it("turns the cents AI model use is counted in into credits", () => {
    expect(creditsFromCents(100)).toBe(1);
    expect(formatRunCreditsWithUnit(creditsFromCents(130))).toBe("1.3 credits");
    expect(formatRunCreditsWithUnit(creditsFromCents(24))).toBe("0.24 credits");
  });

  it("never shows a small charge as 0", () => {
    expect(formatRunCredits(0.0025)).toBe("0.0025");
    expect(formatRunCreditsWithUnit(0.00512)).toBe("0.0051 credits");
    expect(formatRunCredits(0)).toBe("0");
    expect(formatRunCredits(0.25)).toBe("0.25");
    // The API's decimal text of 3,456 tokens at $2 a million.
    expect(formatCreditTotal(Number("0.0069120000"))).toBe("0.0069");
    expect(formatCreditTotal(0)).toBe("0");
    expect(formatCreditTotal(21.5)).toBe("21.5");
    expect(formatCreditTotal(1200.254)).toBe("1,200.25");
  });
});

// Credit limits are stored as decimals, so the API can send "130.00".
describe("reading credit amounts the API sends", () => {
  it.each([
    [130, 130],
    ["130.00", 130],
    ["1.30", 1.3],
    [" 12.5 ", 12.5],
    ["0", 0],
  ])("reads %j as %j", (raw, expected) => {
    expect(parseCredits(raw)).toBe(expected);
  });

  it.each([
    null,
    undefined,
    "",
    "abc",
    "1e3",
    "12,5",
    Number.NaN,
    Infinity,
    {},
  ])("reads %j as no amount", (raw) => {
    expect(parseCredits(raw)).toBeNull();
  });

  it("formats decimal text the same as the number", () => {
    expect(formatRunCreditsUsd("130.00")).toBe("$130.00");
    expect(formatRunCredits("124.00")).toBe("124");
    expect(formatRunCreditsWithUnit("1.00")).toBe("1 credit");
    expect(formatRunCreditsWithUnit("1500.00")).toBe("1,500 credits");
    expect(formatRunCreditsUsd("abc")).toBe("$0.00");
  });

  it("shows a limit exactly as set, cents included", () => {
    expect(formatCreditLimit("1500.00")).toBe("1,500");
    expect(formatCreditLimit("1.30")).toBe("1.3");
    expect(formatCreditLimit(12.5)).toBe("12.5");
    expect(formatCreditLimit(null)).toBe("");
  });

  it("starts a limit input from the plain number", () => {
    expect(creditLimitInputValue("130.00")).toBe("130");
    expect(creditLimitInputValue("1.30")).toBe("1.3");
    expect(creditLimitInputValue(2500)).toBe("2500");
    expect(creditLimitInputValue(undefined)).toBe("");
  });
});

// The API takes a limit in credits from 0.01 with up to 2 decimals.
describe("reading a typed credit limit", () => {
  it.each([
    ["130", 130],
    ["12.5", 12.5],
    ["0.01", 0.01],
    [" 100 ", 100],
  ])("takes %j as %j", (typed, expected) => {
    expect(parseCreditLimitInput(typed)).toEqual({
      value: expected,
      error: null,
    });
  });

  it("takes empty text as no limit", () => {
    expect(parseCreditLimitInput("  ")).toEqual({ value: null, error: null });
  });

  it.each([
    ["0", CREDIT_LIMIT_TOO_SMALL_ERROR],
    ["0.00", CREDIT_LIMIT_TOO_SMALL_ERROR],
    ["-3", CREDIT_LIMIT_TOO_SMALL_ERROR],
    ["1.234", CREDIT_LIMIT_TOO_MANY_DECIMALS_ERROR],
    ["abc", CREDIT_LIMIT_NOT_A_NUMBER_ERROR],
    ["1e3", CREDIT_LIMIT_NOT_A_NUMBER_ERROR],
    ["12,5", CREDIT_LIMIT_NOT_A_NUMBER_ERROR],
    [String(MAX_RUN_CREDITS + 1), CREDIT_LIMIT_TOO_LARGE_ERROR],
  ])("refuses %j with a specific error", (typed, expectedError) => {
    expect(parseCreditLimitInput(typed)).toEqual({
      value: null,
      error: expectedError,
    });
  });
});
