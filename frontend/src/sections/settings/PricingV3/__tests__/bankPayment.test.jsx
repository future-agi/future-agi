import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "src/utils/test-utils";
import { useInvoiceHistory } from "src/sections/settings/BillingV2/useInvoiceHistory";
import { endBankPayment, useBankPayment, waitForTheBank } from "../bankPayment";

vi.mock("src/sections/settings/BillingV2/useInvoiceHistory", () => ({
  useInvoiceHistory: vi.fn(() => ({ data: undefined, dataUpdatedAt: 0 })),
}));

const URL = "https://invoice.example/confirm";
const HOUR = 3_600_000;
const waits = (plans) => {
  const { result, unmount } = renderHook(() => useBankPayment(plans));
  const isThere = Boolean(result.current.payment);
  unmount();
  return isThere;
};

describe("a payment that waits for the bank", () => {
  beforeEach(() => {
    sessionStorage.clear();
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("is over when the warm pool is there", () => {
    act(() => waitForTheBank(URL, { addon: "warm", before: "team", packs: 1 }));

    expect(waits({ plan_v2: "team", burst_packs: 1 })).toBe(true);
    expect(waits({ plan_v2: "team", burst_packs: 2 })).toBe(false);
    // And stays so.
    expect(waits({ plan_v2: "team", burst_packs: 1 })).toBe(false);
  });

  it("goes on while the plan cannot be read", () => {
    act(() => waitForTheBank(URL, { plan: "business", before: "Team" }));

    expect(waits({ plan_v2: "team", plan_unavailable: true })).toBe(true);
    expect(waits({ plan_v2: "team" })).toBe(true);
  });

  // Back from the card page without a kept purchase: nobody knows which plan it pays.
  it("is not over beside a paid plan when it does not know what was bought", () => {
    const paid = { plan_v2: "team", billing_interval: "monthly" };
    act(() => waitForTheBank(URL, {}));

    expect(waits(paid)).toBe(true);
    vi.advanceTimersByTime(5 * 60_000);
    useInvoiceHistory.mockReturnValue({
      data: { invoices: [{ status: "paid" }] },
      dataUpdatedAt: Date.now(),
    });
    expect(waits(paid)).toBe(false);
    useInvoiceHistory.mockReturnValue({ data: undefined, dataUpdatedAt: 0 });
  });

  describe("by the list of invoices", () => {
    const TEAM = { plan_v2: "team" };
    const invoice = (status) => ({ status, hosted_invoice_url: URL });
    const listed = (data) =>
      useInvoiceHistory.mockReturnValue({ data, dataUpdatedAt: Date.now() });
    beforeEach(() => {
      act(() => waitForTheBank(URL, { plan: "business", before: "team" }));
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
    act(() => waitForTheBank(URL, { plan: "business", before: "team" }));
    vi.advanceTimersByTime(60_000);
    useInvoiceHistory.mockReturnValue({
      data: { invoices: [] },
      dataUpdatedAt: Date.now(),
    });
    expect(waits({ plan_v2: "team" })).toBe(true);
    useInvoiceHistory.mockReturnValue({ data: undefined, dataUpdatedAt: 0 });
  });

  it("is given up 23 hours after it began, also when the bank asks again", () => {
    const what = { plan: "business", before: "team" };
    act(() => waitForTheBank(URL, what));
    vi.advanceTimersByTime(22 * HOUR);
    act(() => waitForTheBank(URL, what));

    expect(waits({ plan_v2: "team" })).toBe(true);
    vi.advanceTimersByTime(2 * HOUR);
    expect(waits({ plan_v2: "team" })).toBe(false);
  });

  it("is given up in a page that stays open, too", () => {
    act(() => waitForTheBank(URL, { plan: "business", before: "team" }));
    const { result, rerender } = renderHook(() =>
      useBankPayment({ plan_v2: "team" }),
    );
    expect(result.current.payment).not.toBeNull();

    vi.advanceTimersByTime(23 * HOUR + 1);
    // The page reads its plans again, every few seconds.
    rerender();

    expect(result.current.payment).toBeNull();
    expect(useInvoiceHistory).toHaveBeenLastCalledWith(
      expect.objectContaining({ enabled: false }),
    );
  });

  it("leaves two minutes for the plan when its invoice is closed", () => {
    act(() => waitForTheBank(URL, { plan: "business", before: "team" }));
    vi.advanceTimersByTime(5 * 60_000);
    useInvoiceHistory.mockReturnValue({
      data: { invoices: [{ status: "paid" }] },
      dataUpdatedAt: Date.now(),
    });
    const { result } = renderHook(() => useBankPayment({ plan_v2: "team" }));

    expect(result.current).toEqual({ payment: null, isPlanDue: true });
    act(() => vi.advanceTimersByTime(119_000));
    expect(result.current.isPlanDue).toBe(true);
    act(() => vi.advanceTimersByTime(1_000));
    expect(result.current.isPlanDue).toBe(false);
    useInvoiceHistory.mockReturnValue({ data: undefined, dataUpdatedAt: 0 });
  });

  it.each([
    ["added", false],
    ["updated", false],
    [undefined, false],
    ["unchanged", true],
    ["included", true],
    ["cancel_scheduled", true],
    ["already_scheduled", true],
  ])("after a change that the server calls %s", (action, isThere) => {
    act(() => waitForTheBank(URL, { plan: "business", before: "team" }));

    act(() => endBankPayment({ action }));

    expect(waits({ plan_v2: "team" })).toBe(isThere);
  });
});
