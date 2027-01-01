import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import BillingPageV2 from "../BillingPage";

const mockGet = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args) },
  endpoints: {
    settings: {
      v2: {
        billingOverview: "/usage/v2/billing-overview/",
        invoices: "/usage/v2/invoices/",
        invoiceDetail: (id) => `/usage/v2/invoices/${id}/`,
        notifications: "/usage/v2/notifications/",
        budgets: "/usage/v2/budgets/",
        paymentMethods: "/usage/v2/payment-methods/",
      },
    },
  },
}));
vi.mock("src/pages/dashboard/settings/stripeVariables", () => ({
  stripePromise: Promise.resolve({}),
}));

const invoice = {
  id: "inv-1",
  invoice_number: "EXAMPLE-0001",
  period_start: "2027-10-05",
  period_end: "2027-11-01",
  plan: "team",
  total: 10,
  status: "paid",
};

const renderInvoices = (...invoices) => renderHistory({ invoices });

async function renderHistory(history) {
  mockGet.mockImplementation((url) =>
    url === "/usage/v2/invoices/"
      ? Promise.resolve({ data: { result: history } })
      : Promise.resolve({ data: { result: { plan: "team", line_items: [] } } }),
  );
  render(<BillingPageV2 />);
  await screen.findByText("Invoice History");
}

describe("the invoice list", () => {
  beforeEach(() => vi.clearAllMocks());

  it("shows the period and the number that is printed on the invoice", async () => {
    await renderInvoices(invoice);

    expect(await screen.findByText("Oct 5 – Nov 1, 2027")).toBeInTheDocument();
    expect(screen.getByText("EXAMPLE-0001")).toBeInTheDocument();
  });

  it("does not open the row when the number is selected to copy it", async () => {
    await renderInvoices(invoice);
    const detail = "/usage/v2/invoices/inv-1/";

    fireEvent.click(await screen.findByText("EXAMPLE-0001"));
    expect(mockGet).not.toHaveBeenCalledWith(detail);

    fireEvent.click(screen.getByText("Oct 5 – Nov 1, 2027"));
    expect(mockGet).toHaveBeenCalledWith(detail);
  });

  it.each([invoice.period_start, null])(
    "shows one date when the end is %s",
    async (end) => {
      await renderInvoices({ ...invoice, period_end: end });

      expect(await screen.findByText("Oct 5, 2027")).toBeInTheDocument();
      expect(screen.queryByText(/Oct 5.* –/)).not.toBeInTheDocument();
    },
  );

  it("shows the row of an invoice that has no number yet", async () => {
    await renderInvoices({ ...invoice, invoice_number: null });

    expect(await screen.findByText("Oct 5 – Nov 1, 2027")).toBeInTheDocument();
    expect(screen.queryByText("null")).not.toBeInTheDocument();
  });

  it("says what an invoice below zero keeps, and does not call it paid", async () => {
    await renderInvoices({
      ...invoice,
      total: -0.11,
      amount_paid_usd: 0,
      balance_applied_usd: 0,
      kept_for_next_invoice_usd: 0.11,
    });

    expect(
      await screen.findByText("$0.11 kept for your next invoice"),
    ).toBeInTheDocument();
    expect(screen.getByText("Credit")).toBeInTheDocument();
    expect(screen.queryByText("Paid")).not.toBeInTheDocument();
  });

  it.each([
    [0.11, 4.94, "$0.11 from your balance, $4.94 paid by card"],
    [5.05, 0, "$5.05 from your balance"],
  ])("says that %s came from the balance", async (balance, card, text) => {
    await renderInvoices({
      ...invoice,
      total: 5.05,
      amount_paid_usd: card,
      balance_applied_usd: balance,
      kept_for_next_invoice_usd: 0,
    });

    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(screen.getByText("$5.05")).toBeInTheDocument();
    expect(screen.getByText("Paid")).toBeInTheDocument();
  });

  it.each([
    ["an older server", {}],
    [
      "an invoice only we have",
      {
        amount_paid_usd: null,
        balance_applied_usd: null,
        kept_for_next_invoice_usd: null,
      },
    ],
    [
      "one the card paid in full",
      {
        amount_paid_usd: 10,
        balance_applied_usd: 0,
        kept_for_next_invoice_usd: 0,
      },
    ],
  ])("shows only the total for %s", async (_, figures) => {
    await renderInvoices({ ...invoice, ...figures });

    expect(await screen.findByText("Paid")).toBeInTheDocument();
    expect(
      screen.queryByText(/from your balance|paid by card|kept for your/),
    ).not.toBeInTheDocument();
  });

  it.each([
    ["the whole list", { invoices: [invoice] }],
    ["a part of the list", { invoices: [invoice], incomplete: true }],
    ["no invoice that could be read", { invoices: [], incomplete: true }],
  ])("names the credit that is kept now, with %s", async (_, history) => {
    await renderHistory({ ...history, held_credit_usd: 0.11 });

    expect(
      await screen.findByText(
        "$0.11 is kept from earlier invoices and comes off your next one.",
      ),
    ).toBeInTheDocument();
  });

  it.each([0, null, undefined])("names no kept credit for %s", async (held) => {
    await renderHistory({ invoices: [invoice], held_credit_usd: held });

    await screen.findByText("EXAMPLE-0001");
    expect(screen.queryByText(/kept from earlier/)).not.toBeInTheDocument();
  });

  it("does not promise the first invoice only for the end of the period", async () => {
    await renderInvoices();

    expect(await screen.findByText("No invoices yet")).toBeInTheDocument();
    expect(
      screen.getByText("An invoice appears here as soon as it is issued."),
    ).toBeInTheDocument();
  });
});
