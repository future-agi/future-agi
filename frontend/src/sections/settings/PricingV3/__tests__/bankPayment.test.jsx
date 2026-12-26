import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "src/utils/test-utils";
import { useInvoiceHistory } from "src/sections/settings/BillingV2/useInvoiceHistory";
import { goToTheBank, useBankPayment } from "../bankPayment";

vi.mock("src/sections/settings/BillingV2/useInvoiceHistory", () => ({
  useInvoiceHistory: vi.fn(() => ({ data: undefined, dataUpdatedAt: 0 })),
}));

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

  describe("by the list of invoices", () => {
    const TEAM = { plan_v2: "team" };
    const invoice = (status) => ({ status, hosted_invoice_url: URL });
    const listed = (data) =>
      useInvoiceHistory.mockReturnValue({ data, dataUpdatedAt: Date.now() });
    beforeEach(() => {
      act(() => goToTheBank(URL, { plan: "business", before: "team" }));
      vi.advanceTimersByTime(5 * 60_000);
    });
    afterEach(() =>
      useInvoiceHistory.mockReturnValue({ data: undefined, dataUpdatedAt: 0 }),
    );

    it.each([
      ["voided", [invoice("void"), invoice("paid")]],
      ["paid", [invoice("paid")]],
      ["gone", []],
    ])("is over when its invoice is %s", (_name, invoices) => {
      listed({ invoices });
      expect(waits(TEAM)).toBe(false);
      listed(undefined);
      expect(waits(TEAM)).toBe(false);
    });

    it.each([
      ["an invoice is open", { invoices: [invoice("paid"), invoice("open")] }],
      ["the list could not be read", {}],
      [
        "the provider's invoices are missing in it",
        { invoices: [], incomplete: true },
      ],
    ])("waits on while %s", (_name, history) => {
      listed(history);
      expect(waits(TEAM)).toBe(true);
    });

    it("is over when only card payments are missing in the list", () => {
      listed({ invoices: [], incomplete: true, missing: "payments" });
      expect(waits(TEAM)).toBe(false);
    });
  });

  it("does not believe a list that can be from before the payment", () => {
    act(() => goToTheBank(URL, { plan: "business", before: "team" }));
    vi.advanceTimersByTime(60_000);
    useInvoiceHistory.mockReturnValue({
      data: { invoices: [] },
      dataUpdatedAt: Date.now(),
    });
    expect(waits({ plan_v2: "team" })).toBe(true);
    useInvoiceHistory.mockReturnValue({ data: undefined, dataUpdatedAt: 0 });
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
