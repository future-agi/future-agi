import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import BillingPage from "../BillingPage";

const mocks = vi.hoisted(() => ({ get: vi.fn(), credits: {} }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: (...args) => mocks.get(...args) },
}));
vi.mock("../useCentralBilling", async (importOriginal) => ({
  ...(await importOriginal()),
  useCentralBilling: () => mocks.credits,
}));
vi.mock("../gateway-credits/GatewayCreditsSection", () => ({
  default: () => <div data-testid="credits-form" />,
}));
vi.mock("../AutoReloadSettingsCard", () => ({
  default: () => <div data-testid="reload-card" />,
}));
vi.mock("../SpendLimitCard", () => ({ default: () => null }));
vi.mock("../BudgetManager", () => ({ default: () => null }));
vi.mock("../DataRetentionSection", () => ({ default: () => null }));
vi.mock("../PaymentMethods", () => ({ default: () => null }));
vi.mock("../BillingDetails", () => ({ default: () => null }));

const USAGE = {
  line_type: "usage",
  dimension: "sandbox_vcpu_hours",
  description: "Sandbox Compute: 208.3333 vcpu_hour (2026-11)",
  quantity: "208.3333",
  unit: "vcpu_hour",
  unit_price: "0.0480",
  amount: "10.0000",
};
let invoice;
let overview;
let replies;
beforeEach(() => {
  mocks.credits = { platformWalletAvailable: false };
  overview = { plan: "team", period: "2026-12", total: 0 };
  invoice = {
    id: "inv-1",
    period_start: "2026-11-01",
    period_end: "2026-11-30",
    plan: "team",
    total: 29,
    status: "paid",
    stripe_invoice_id: "in_1",
  };
  replies = {
    detail: { line_items: [USAGE], invoice: { usage_total: 10, total: 10 } },
    breakdown: {
      groups: {
        plan: [{ name: "Team", amount_usd: 29 }],
        usage: [{ description: "Usage", amount_usd: 10 }],
        credits: [{ description: "Plan minimum credit", amount_usd: -10 }],
      },
    },
  };
  mocks.get.mockReset();
  mocks.get.mockImplementation(async (url) => {
    if (url.includes("breakdown"))
      return { data: { result: replies.breakdown } };
    if (url.includes("/invoices/inv-1")) {
      if (!replies.detail) throw { statusCode: 500 };
      return { data: { result: replies.detail } };
    }
    if (url.includes("invoices"))
      return { data: { result: { invoices: [invoice] } } };
    return {
      data: { result: url.includes("billing-overview") ? overview : {} },
    };
  });
});
const show = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <BillingPage />
    </QueryClientProvider>,
  );
const open = async () =>
  fireEvent.click(await screen.findByTestId("invoice-plan-inv-1"));
const askedBreakdown = () =>
  mocks.get.mock.calls.some(([url]) => url.includes("breakdown"));

describe("an opened invoice", () => {
  it("lists plan, usage and credits down to the amount of its row", async () => {
    show();
    await open();
    const lines = await screen.findByTestId("invoice-lines-inv-1");
    expect(within(lines).getByText("Team").closest("tr")).toHaveTextContent(
      "$29.00",
    );
    expect(
      within(lines).getByText("Plan minimum credit").closest("tr"),
    ).toHaveTextContent("-$10.00");
    expect(screen.getByTestId("invoice-total-inv-1")).toHaveTextContent(
      "Total$29.00",
    );
    fireEvent.click(
      within(lines).getByRole("button", { name: "Show Compute lines" }),
    );
    const row = within(lines).getByText("Sandbox Compute").closest("tr");
    expect(row).toHaveTextContent("208.3333 vCPU-hours");
    expect(row).toHaveTextContent("$0.048 per vCPU-hour");
    expect(lines.textContent).not.toMatch(/vcpu_hour|—/);
  });

  it.each([
    ["the list", (figures) => Object.assign(invoice, figures)],
    [
      "the invoice itself",
      (figures) => Object.assign(replies.detail.invoice, figures),
    ],
    [
      "the breakdown, in text",
      (figures) =>
        Object.assign(
          replies.breakdown,
          Object.fromEntries(
            Object.entries(figures).map(([key, value]) => [key, String(value)]),
          ),
        ),
    ],
  ])("says what paid it, from %s", async (_, put) => {
    put({ amount_paid_usd: 28.89, balance_applied_usd: 0.11 });
    show();
    await open();

    const lines = await screen.findByTestId("invoice-lines-inv-1");
    const row = (label) => within(lines).getByText(label).closest("tr");
    expect(row("From your balance")).toHaveTextContent("-$0.11");
    expect(row("Paid by card")).toHaveTextContent("$28.89");
    expect(screen.getByTestId("invoice-total-inv-1")).toHaveTextContent(
      "$29.00",
    );
  });

  it("does not ask the payment provider when the reply adds up", async () => {
    invoice.total = 325;
    replies.detail.invoice = {
      platform_fee: 330,
      unconsumed_minimum_usd: 80,
      addon_fees_usd: 250,
      credits_applied: 15,
    };
    show();
    await open();
    expect(await screen.findByText("Add-on fees")).toBeInTheDocument();
    expect(screen.getByText("Credits applied")).toBeInTheDocument();
    expect(screen.getByTestId("invoice-total-inv-1")).toHaveTextContent(
      "$325.00",
    );
    expect(askedBreakdown()).toBe(false);
  });

  it("names a difference it cannot explain", async () => {
    delete invoice.stripe_invoice_id;
    show();
    await open();
    expect(
      (await screen.findByText("Other charges and adjustments")).closest("tr"),
    ).toHaveTextContent("$19.00");
    expect(askedBreakdown()).toBe(false);
  });

  it("offers to read again what could not be read", async () => {
    replies.detail = null;
    show();
    await open();
    expect(
      await screen.findByText(/details of this invoice couldn't be loaded/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/No line item details/)).toBeNull();
  });
});

describe("the status of an invoice", () => {
  it.each([
    ["Settled", { status: "finalized", total: 0, stripe_invoice_id: null }],
    ["Settled", { status: "paid", total: 0, settled: true }],
    ["Closed", { status: "finalized", total: 12, stripe_invoice_id: null }],
    ["Pending", { status: "finalized", total: 12 }],
    ["Paid", { status: "paid", total: 12 }],
    ["Covered by contract", { status: "covered_by_contract", total: 12 }],
  ])("is %s for %o", async (label, fields) => {
    Object.assign(invoice, fields);
    show();
    expect(await screen.findByText(label)).toBeInTheDocument();
  });

  it("keeps a settled paid invoice paid and shows its fee, credits, and total", async () => {
    Object.assign(invoice, { status: "paid", settled: true, total: 29 });
    replies.detail = {
      line_items: [],
      invoice: { platform_fee: 34, credits_applied: 5, total: 29 },
    };
    show();
    expect(await screen.findByText("Paid")).toBeInTheDocument();
    await open();
    const lines = await screen.findByTestId("invoice-lines-inv-1");
    expect(within(lines).getByText("Monthly platform fee")).toBeInTheDocument();
    expect(within(lines).getByText("Credits applied")).toBeInTheDocument();
    expect(screen.getByTestId("invoice-total-inv-1")).toHaveTextContent(
      "$29.00",
    );
  });
});

describe("the current period", () => {
  it.each([
    [
      false,
      { date: "2027-01-01", amount_usd: 312 },
      "Your first yearly payment of $312.00 is due Jan 1, 2027",
    ],
    [false, null, null],
    [null, null, null],
  ])(
    "yearly_fee_paid %s with %o is not called paid",
    async (paid, payment, text) => {
      Object.assign(overview, {
        billing_interval: "annual",
        plan_minimum_usd: 1.68,
        yearly_fee_paid: paid,
        first_yearly_payment: payment,
      });
      show();
      await screen.findByText("Current Period");

      expect(screen.queryByText(/already paid/i)).not.toBeInTheDocument();
      const line = screen.queryByTestId("billing-yearly-plan");
      expect(line?.textContent ?? null).toBe(text);
    },
  );

  it("does not ask a yearly customer for a month that is paid", async () => {
    overview = {
      plan: "team",
      plan_display_name: "Team",
      period: "2026-12",
      is_pricing_v2: true,
      billing_interval: "annual",
      plan_fee_interval_usd: 312,
      plan_fee_monthly_equivalent_usd: 26,
      plan_minimum_usd: 26,
      unconsumed_minimum_usd: 16,
      platform_fee: 16,
      eligible_usage_usd: 10,
      passthrough_usage_usd: 0,
      total: 26,
    };
    show();
    expect(await screen.findByTestId("statement-total-due")).toHaveTextContent(
      "$0.00",
    );
    expect(screen.getByTestId("billing-yearly-plan")).toHaveTextContent(
      "already paid",
    );
    expect(screen.getByTestId("billing-plan-price")).toHaveTextContent(
      "Team plan: $312.00/yr, includes $26.00 of platform usage each month",
    );
  });

  it("says of an older plan which month's usage the invoice is for", async () => {
    overview = {
      plan: "boost",
      period: "2026-12",
      total: 50,
      line_items: [{ description: "Storage: 75.0 GB (2026-11)", amount: 50 }],
    };
    show();
    expect(
      await screen.findByTestId("billing-current-period"),
    ).toHaveTextContent(
      "December 2026 invoice, for the usage of November 2026",
    );
  });
});

describe("automatic reload has one form", () => {
  const wallet = {
    enabled: true,
    wallet_enabled: true,
    billing_available: true,
    auto_reload: { enabled: false },
  };
  it.each([
    [
      "that of the credits",
      { platformWalletAvailable: true, wallet },
      true,
      false,
    ],
    [
      "the card, without credits",
      { platformWalletAvailable: false },
      false,
      true,
    ],
    [
      "the card, where credits cannot be bought",
      {
        platformWalletAvailable: true,
        wallet: { ...wallet, billing_available: false },
      },
      true,
      true,
    ],
    [
      "the card, when the credits cannot be read",
      { platformWalletAvailable: true, creditsError: true, wallet },
      false,
      true,
    ],
    [
      "none until it is known which",
      { platformWalletAvailable: false, isLoading: true },
      false,
      false,
    ],
  ])("%s", async (_name, credits, form, card) => {
    mocks.credits = credits;
    show();
    await screen.findByText("Current Period");
    expect(Boolean(screen.queryByTestId("credits-form"))).toBe(form);
    expect(Boolean(screen.queryByTestId("reload-card"))).toBe(card);
  });
});
