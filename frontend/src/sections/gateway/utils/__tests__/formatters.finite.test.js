import { describe, expect, it } from "vitest";

import {
  EMPTY,
  formatCount,
  formatDate,
  formatDateTime,
  formatLatency,
  formatNumber,
  formatPercent,
  formatTokens,
} from "../formatters";

describe("gateway formatters over values that are no figure", () => {
  it.each([undefined, null, "x", Number.NaN, Infinity, -Infinity])(
    "read %s as missing",
    (value) => {
      for (const format of [
        formatCount,
        formatLatency,
        formatNumber,
        formatPercent,
        formatTokens,
      ]) {
        expect(format(value)).toBe(EMPTY);
      }
    },
  );

  it("read a malformed date as missing", () => {
    expect(formatDate("soon")).toBe(EMPTY);
    expect(formatDateTime("soon")).toBe(EMPTY);
    expect(formatDate("2026-12-30T12:00:00Z")).toMatch(/Dec 30, 2026/);
  });
});
