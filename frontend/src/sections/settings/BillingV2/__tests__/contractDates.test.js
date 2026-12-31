import { describe, expect, it } from "vitest";
import {
  formatUtcDate,
  formatUtcMonth,
  formatUtcRange,
  formatUtcShortMonth,
} from "../contractDates";

// Run with TZ=UTC and TZ=Asia/Kolkata: the viewer's time zone changes nothing.
describe("a day", () => {
  it.each([
    ["2026-12-01", "Dec 1, 2026"],
    ["2026-12-01T00:00:00Z", "Dec 1, 2026"],
    ["2026-12-01T00:00:00", "Dec 1, 2026"],
    ["2026-12-01 00:00:00", "Dec 1, 2026"],
    ["2026-12-01T23:59:59.999", "Dec 1, 2026"],
    ["2026-12-01 23:59:59.123456", "Dec 1, 2026"],
    ["2026-12-01 00:00:00+00:00", "Dec 1, 2026"],
    ["2026-12-01T00:00:00+05:30", "Nov 30, 2026"],
    ["2028-02-29", "Feb 29, 2028"],
    ["2026-02-29", null],
    ["2026-02-30", null],
    ["2026-02-30T10:00:00Z", null],
    ["2026-13-01", null],
    ["2026-12-01T25:00:00", null],
    ["soon", null],
    ["", null],
    [null, null],
    [1796083200, null],
  ])("written %s is %s", (value, text) => {
    expect(formatUtcDate(value)).toBe(text);
  });
});

it.each([
  ["2026-12", "December", "Dec 2026"],
  ["2026-12-01T00:00:00", "December", "Dec 2026"],
  ["December 2026", "December", "Dec 2026"],
  ["Dec 2026", "December", "Dec 2026"],
  ["january 2027", "January", "Jan 2027"],
  ["2026-13", null, null],
  ["Someday 2026", null, null],
])("the month written %s is %s, in short %s", (value, long, short) => {
  expect(formatUtcMonth(value)).toBe(long);
  expect(formatUtcShortMonth(value)).toBe(short);
});

describe("a range of days", () => {
  it.each([
    ["2026-12-01", "2026-12-31", "Dec 1 – 31, 2026"],
    ["2026-10-05", "2026-11-01", "Oct 5 – Nov 1, 2026"],
    ["2026-12-29", "2027-01-01", "Dec 29, 2026 – Jan 1, 2027"],
    ["2026-12-29", "2026-12-29", "Dec 29, 2026"],
    ["2026-12-29", null, "Dec 29, 2026"],
    [null, "2026-12-29", "Dec 29, 2026"],
    ["2026-12-29T23:59:59Z", "not a day", "Dec 29, 2026"],
    [null, undefined, null],
  ])("from %s to %s is %s", (start, end, text) => {
    expect(formatUtcRange(start, end)).toBe(text);
  });
});

it.each([
  ["2026-12", "Dec 2026"],
  ["2027-01-31", "Jan 2027"],
  ["", null],
])("the month of %s is %s", (value, text) => {
  expect(formatUtcShortMonth(value)).toBe(text);
});
