import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import BillingPageV2 from "../BillingPage";

const mockGet = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args) },
  endpoints: {
    settings: {
      v2: {
        billingOverview: "/usage/v2/billing-overview/",
        invoices: "/usage/v2/invoices/",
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

const PAYMENT_URL = "https://invoice.example/confirm";
const MINUTE = 60_000;

// What Plans & Pricing keeps when the bank asks.
const keepPayment = (payment) =>
  sessionStorage.setItem(
    "payment-at-the-bank",
    JSON.stringify({
      plan: "business",
      before: "team",
      url: PAYMENT_URL,
      savedAt: Date.now() - 5 * MINUTE,
      organization: null,
      ...payment,
    }),
  );

async function openPage(invoiceStatus = "open") {
  const answers = {
    "/usage/v2/billing-overview/": { plan: "team", line_items: [] },
    "/usage/v2/invoices/": {
      invoices: [
        {
          id: "in_1",
          status: invoiceStatus,
          total: 1,
          period_start: "2026-12-01",
          period_end: "2026-12-31",
        },
      ],
    },
  };
  mockGet.mockImplementation((url) =>
    Promise.resolve({ data: { result: answers[url] ?? {} } }),
  );
  render(<BillingPageV2 />);
  await screen.findByText("Current Period");
  await screen.findByText(invoiceStatus === "open" ? "Due" : "Paid");
}

const notice = () => screen.queryByTestId("bank-payment-notice");

describe("a payment that waits for the bank, on the billing page", () => {
  beforeEach(() => sessionStorage.clear());
  afterEach(() => sessionStorage.clear());

  it("says so while its invoice is open, with the way there", async () => {
    keepPayment();
    await openPage();

    expect(notice()).toHaveTextContent("You are not charged twice");
    expect(
      within(notice()).getByRole("link", { name: "Go to the payment" }),
    ).toHaveAttribute("href", PAYMENT_URL);
  });

  it("says nothing once the invoice is paid", async () => {
    keepPayment();
    await openPage("paid");

    await waitFor(() => expect(notice()).not.toBeInTheDocument());
    expect(sessionStorage.getItem("payment-at-the-bank")).toBeNull();
  });

  it.each([
    ["nothing waits", () => {}],
    [
      "it belongs to another organization",
      () => keepPayment({ organization: "other" }),
    ],
  ])("says nothing when %s", async (_name, prepare) => {
    prepare();
    await openPage();

    expect(notice()).not.toBeInTheDocument();
  });

  it("can be closed", async () => {
    keepPayment();
    await openPage();

    fireEvent.click(within(notice()).getByRole("button", { name: "Close" }));

    expect(notice()).not.toBeInTheDocument();
  });
});
