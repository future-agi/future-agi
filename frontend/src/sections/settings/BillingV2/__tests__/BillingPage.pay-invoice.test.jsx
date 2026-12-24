import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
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

const invoice = (status) => ({
  id: `inv-${status}`,
  period_start: "2027-10-01",
  period_end: "2027-10-31",
  plan: "team",
  total: 10,
  status,
  hosted_invoice_url: `https://invoice.example/${status}`,
});

async function renderInvoices(...invoices) {
  mockGet.mockImplementation((url) =>
    url === "/usage/v2/invoices/"
      ? Promise.resolve({ data: { result: { invoices } } })
      : Promise.resolve({ data: { result: { plan: "team", line_items: [] } } }),
  );
  render(<BillingPageV2 />);
  await screen.findByText("Invoice History");
  await screen.findAllByText("2027-10-01 — 2027-10-31");
}

describe("paying an invoice from the billing page", () => {
  beforeEach(() => vi.clearAllMocks());

  it("keeps the places the payment notice links to", async () => {
    await renderInvoices(invoice("failed"));
    expect(document.getElementById("billing-invoices")).toHaveTextContent(
      "Invoice History",
    );
    expect(
      document.getElementById("billing-payment-methods"),
    ).toBeInTheDocument();
  });

  it.each([
    ["failed", "Failed"],
    ["open", "Due"],
    ["uncollectible", "Uncollectible"],
  ])("offers to pay a %s invoice", async (status, label) => {
    await renderInvoices(invoice(status));
    expect(screen.getByText(label)).toBeInTheDocument();
    const pay = screen.getByRole("link", { name: "Pay invoice" });
    expect(pay).toHaveAttribute("href", `https://invoice.example/${status}`);
    // The address is personal: session replay keeps only a blocked box.
    expect(pay).toHaveAttribute("data-sentry-block", "");
    expect(pay).toHaveClass("ph-no-capture");
  });

  it("offers nothing for paid, void and draft invoices, or without an address", async () => {
    await renderInvoices(invoice("paid"), invoice("void"), invoice("draft"), {
      ...invoice("failed"),
      hosted_invoice_url: null,
    });
    expect(
      screen.queryByRole("link", { name: "Pay invoice" }),
    ).not.toBeInTheDocument();
  });
});
