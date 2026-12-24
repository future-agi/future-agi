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

async function renderInvoices(...invoices) {
  mockGet.mockImplementation((url) =>
    url === "/usage/v2/invoices/"
      ? Promise.resolve({ data: { result: { invoices } } })
      : Promise.resolve({ data: { result: { plan: "team", line_items: [] } } }),
  );
  render(<BillingPageV2 />);
  await screen.findByText("Invoice History");
}

describe("the invoice list", () => {
  beforeEach(() => vi.clearAllMocks());

  it("shows the period and the number that is printed on the invoice", async () => {
    await renderInvoices(invoice);

    expect(
      await screen.findByText("2027-10-05 — 2027-11-01"),
    ).toBeInTheDocument();
    expect(screen.getByText("EXAMPLE-0001")).toBeInTheDocument();
  });

  it("does not open the row when the number is selected to copy it", async () => {
    await renderInvoices(invoice);
    const detail = "/usage/v2/invoices/inv-1/";

    fireEvent.click(await screen.findByText("EXAMPLE-0001"));
    expect(mockGet).not.toHaveBeenCalledWith(detail);

    fireEvent.click(screen.getByText("2027-10-05 — 2027-11-01"));
    expect(mockGet).toHaveBeenCalledWith(detail);
  });

  it.each([invoice.period_start, null])(
    "shows one date when the end is %s",
    async (end) => {
      await renderInvoices({ ...invoice, period_end: end });

      expect(await screen.findByText("2027-10-05")).toBeInTheDocument();
      expect(screen.queryByText(/2027-10-05 —/)).not.toBeInTheDocument();
    },
  );

  it("shows the row of an invoice that has no number yet", async () => {
    await renderInvoices({ ...invoice, invoice_number: null });

    expect(
      await screen.findByText("2027-10-05 — 2027-11-01"),
    ).toBeInTheDocument();
    expect(screen.queryByText("null")).not.toBeInTheDocument();
  });

  it("does not promise the first invoice only for the end of the period", async () => {
    await renderInvoices();

    expect(await screen.findByText("No invoices yet")).toBeInTheDocument();
    expect(
      screen.getByText("An invoice appears here as soon as it is issued."),
    ).toBeInTheDocument();
  });
});
