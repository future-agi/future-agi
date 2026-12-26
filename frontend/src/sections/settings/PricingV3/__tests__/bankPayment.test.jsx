import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "src/utils/test-utils";
import { goToTheBank, useBankPayment } from "../bankPayment";

const URL = "https://invoice.example/confirm";
const HOUR = 3_600_000;
const waits = (plans) => {
  const { result, unmount } = renderHook(() => useBankPayment(plans));
  const isThere = Boolean(result.current);
  unmount();
  return isThere;
};

describe("a payment that waits for the bank", () => {
  beforeEach(() => {
    sessionStorage.clear();
    vi.useFakeTimers();
    vi.stubGlobal("location", { href: "" });
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("is over when the warm pool is there", () => {
    act(() => goToTheBank(URL, { addon: "warm", before: "team", packs: 1 }));

    expect(waits({ plan_v2: "team", burst_packs: 1 })).toBe(true);
    expect(waits({ plan_v2: "team", burst_packs: 2 })).toBe(false);
    // And stays so.
    expect(waits({ plan_v2: "team", burst_packs: 1 })).toBe(false);
  });

  it("goes on while the plan cannot be read", () => {
    act(() => goToTheBank(URL, { plan: "business", before: "Team" }));

    expect(waits({ plan_v2: "team", plan_unavailable: true })).toBe(true);
    expect(waits({ plan_v2: "team" })).toBe(true);
  });

  it("is given up 23 hours after it began, also when the bank was visited again", () => {
    const what = { plan: "business", before: "team" };
    act(() => goToTheBank(URL, what));
    vi.advanceTimersByTime(22 * HOUR);
    act(() => goToTheBank(URL, what));

    expect(waits({ plan_v2: "team" })).toBe(true);
    vi.advanceTimersByTime(2 * HOUR);
    expect(waits({ plan_v2: "team" })).toBe(false);
  });
});
