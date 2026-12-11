import { afterEach, describe, expect, it, vi } from "vitest";
import { getMaxSelectableDate, isDateSelectable } from "../dateRangeLimits";

describe("dateRangeLimits", () => {
  const maxDate = new Date("2026-07-08T23:59:59.999");

  afterEach(() => {
    vi.useRealTimers();
  });

  it("treats dates through the max date as selectable", () => {
    expect(isDateSelectable(new Date("2026-07-08T00:00:00"), maxDate)).toBe(
      true,
    );
    expect(isDateSelectable(new Date("2026-07-08T23:59:59.999"), maxDate)).toBe(
      true,
    );
    expect(isDateSelectable(new Date("2025-01-01T00:00:00"), maxDate)).toBe(
      true,
    );
  });

  it("rejects dates after the max date", () => {
    expect(isDateSelectable(new Date("2026-07-09T00:00:00"), maxDate)).toBe(
      false,
    );
  });

  it("rejects invalid dates, with or without a cap", () => {
    expect(isDateSelectable(new Date("invalid"), maxDate)).toBe(false);
    expect(isDateSelectable(new Date("invalid"), null)).toBe(false);
  });

  it("caps at the end of today unless future dates are allowed", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-02T10:00:00"));
    const cap = getMaxSelectableDate();
    expect(cap).toEqual(new Date("2026-12-02T23:59:59.999"));
    expect(isDateSelectable(new Date("2026-12-02T18:00:00"), cap)).toBe(true);
    expect(isDateSelectable(new Date("2026-12-03T00:00:00"), cap)).toBe(false);

    expect(getMaxSelectableDate(true)).toBeNull();
    expect(isDateSelectable(new Date("2026-12-03T00:00:00"), null)).toBe(true);
  });
});
