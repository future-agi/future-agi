import { beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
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

const planInvoice = {
  id: "in_1",
  period_start: "2027-10-01",
  period_end: "2027-10-31",
  plan: "team",
  total: 10,
  status: "paid",
  hosted_invoice_url: "https://invoice.example/in_1",
};
const creditPayment = {
  id: "ch_1",
  kind: "credits",
  period_start: "2027-10-05",
  period_end: "2027-10-05",
  plan: null,
  plans: [],
  total: 10,
  amount_refunded: 0,
  status: "paid",
  hosted_invoice_url: null,
  receipt_url: "https://receipt.example/ch_1",
};

let older;
let olderInvoices;
let unread;

function mockInvoices(invoices) {
  mockGet.mockImplementation((url) =>
    url === "/usage/v2/invoices/"
      ? Promise.resolve({
          data: {
            result: {
              invoices,
              older_payments_left_out: older,
              older_invoices_left_out: olderInvoices,
              ...unread,
            },
          },
        })
      : Promise.resolve({ data: { result: { plan: "team", line_items: [] } } }),
  );
}

async function renderInvoices(...invoices) {
  mockInvoices(invoices);
  render(<BillingPageV2 />);
  await screen.findByText("Invoice History");
  await screen.findAllByText(/^Oct \d.*, 2027$/);
}

describe("the receipt of a payment", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    older = undefined;
    olderInvoices = undefined;
    unread = undefined;
  });

  it("opens the receipt of credits, and does not open the row", async () => {
    await renderInvoices(creditPayment);

    expect(screen.getByTestId("invoice-plan-ch_1")).toHaveTextContent(
      "Credits",
    );
    const receipt = screen.getByRole("link", {
      name: "Receipt of Oct 5, 2027",
    });
    expect(receipt).toHaveAttribute("href", "https://receipt.example/ch_1");
    // The address is personal: session replay keeps only a blocked box.
    expect(receipt).toHaveAttribute("data-sentry-block", "");
    expect(receipt).toHaveClass("ph-no-capture");

    fireEvent.click(receipt);
    expect(mockGet).not.toHaveBeenCalledWith("/usage/v2/invoices/ch_1/");
  });

  it("opens the page of a paid plan invoice, which holds its receipt", async () => {
    await renderInvoices(planInvoice);

    expect(screen.getByRole("link", { name: /^Receipt/ })).toHaveAttribute(
      "href",
      "https://invoice.example/in_1",
    );
  });

  it("offers no receipt where nothing was paid", async () => {
    await renderInvoices(
      { ...planInvoice, id: "in_2", status: "open" },
      { ...planInvoice, id: "in_3", total: 0 },
      { ...planInvoice, id: "in_4", hosted_invoice_url: null },
    );

    expect(
      screen.queryByRole("link", { name: /^Receipt/ }),
    ).not.toBeInTheDocument();
  });

  it.each([
    [10, "Refunded"],
    [4, "Partly refunded"],
  ])("says when %s of 10 was given back", async (refunded, label) => {
    await renderInvoices({ ...creditPayment, amount_refunded: refunded });

    expect(screen.getByText(label)).toBeInTheDocument();
    expect(screen.queryByText("Paid")).not.toBeInTheDocument();

    // The opened row says how much.
    fireEvent.click(screen.getByText(label));
    expect(
      await screen.findByText(`$${refunded}.00 was given back.`),
    ).toBeInTheDocument();
  });

  it("names the payment as the credit ledger and its download do", async () => {
    await renderInvoices({ ...creditPayment, payment_id: "pi_1" });
    expect(screen.queryByText(/pi_1/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByText("Paid"));
    expect(await screen.findByText("Payment ID pi_1")).toBeInTheDocument();
  });

  it.each([
    [{ receipt_url: null }, 1],
    [{}, 0],
    [{ kind: undefined, receipt_url: null }, 0],
  ])(
    "says when a payment for credits has no receipt: %j",
    async (more, said) => {
      await renderInvoices({ ...creditPayment, ...more });
      expect(screen.queryAllByText("No receipt available")).toHaveLength(said);
    },
  );

  it.each([
    [0, "Dispute raised"],
    [10, "Refunded, dispute raised"],
  ])("says when a payment was disputed, %s given back", async (back, label) => {
    await renderInvoices({
      ...creditPayment,
      amount_refunded: back,
      disputed: true,
    });

    expect(screen.getByText(label)).toBeInTheDocument();
    expect(screen.queryByText("Paid")).not.toBeInTheDocument();
  });

  it("says when older payments are not in the list", async () => {
    await renderInvoices(creditPayment);
    expect(screen.queryByText(/most recent payments/)).toBeNull();
    cleanup();

    older = true;
    await renderInvoices(creditPayment);
    expect(
      screen.getByText(/Only the most recent payments are listed/),
    ).toBeInTheDocument();
  });

  it.each([
    [undefined, /Only the most recent invoices are listed\. Ask support/],
    [true, /Only the most recent invoices and payments are listed\. Ask/],
  ])(
    "says when older invoices are not in the list, payments: %s",
    async (payments, text) => {
      await renderInvoices(planInvoice);
      expect(screen.queryByText(/Only the most recent/)).toBeNull();
      cleanup();

      olderInvoices = true;
      older = payments;
      await renderInvoices(planInvoice);
      expect(screen.getAllByText(/Only the most recent/)).toHaveLength(1);
      expect(screen.getByText(text)).toBeInTheDocument();
    },
  );

  it("does not say that there are no invoices when only older ones exist", async () => {
    olderInvoices = true;
    mockInvoices([]);
    render(<BillingPageV2 />);

    expect(
      await screen.findByText(/Only the most recent invoices are listed/),
    ).toBeInTheDocument();
    expect(screen.queryByText("No invoices yet")).toBeNull();
  });

  it("says that payments are missing when every invoice is there", async () => {
    unread = { incomplete: true, missing: "payments" };
    await renderInvoices(planInvoice);

    expect(
      screen.getByText("Some payments couldn't be loaded."),
    ).toBeInTheDocument();
  });

  it("does not say that there are no invoices when older ones are left out", async () => {
    older = true;
    mockInvoices([]);
    render(<BillingPageV2 />);

    expect(
      await screen.findByText(/Only the most recent payments are listed/),
    ).toBeInTheDocument();
    expect(screen.queryByText("No invoices yet")).toBeNull();
  });
});
