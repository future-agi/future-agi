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

  it("rejects invalid dates", () => {
    expect(isDateSelectable(new Date("invalid"), maxDate)).toBe(false);
  });

  it("preserves an explicit max date and defaults to the end of today", () => {
    expect(getMaxSelectableDate(maxDate)).toBe(maxDate);

    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-02T10:00:00"));
    expect(getMaxSelectableDate()).toEqual(new Date("2026-12-02T23:59:59.999"));
    expect(isDateSelectable(new Date("2026-12-02T18:00:00"))).toBe(true);
    expect(isDateSelectable(new Date("2026-12-03T00:00:00"))).toBe(false);
  });
});
