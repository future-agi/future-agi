import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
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

const invoice = (id, status) => ({
  id,
  status,
  total: 1,
  period_start: "2026-12-01",
  period_end: "2026-12-31",
});

const serverSays = (overview, invoices) => {
  const answers = {
    "/usage/v2/billing-overview/": { line_items: [], ...overview },
    "/usage/v2/invoices/": { invoices },
  };
  mockGet.mockImplementation((url) =>
    Promise.resolve({ data: { result: answers[url] ?? {} } }),
  );
};

async function openPage(invoiceStatus = "open") {
  serverSays({ plan: "team" }, [invoice("in_1", invoiceStatus)]);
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

  it.each(["developer", "team"])(
    "says so while the plan is still %s",
    async (plan) => {
      keepPayment({ before: plan });
      serverSays({ plan, plan_v2: plan }, [invoice("in_1", "open")]);
      render(<BillingPageV2 />);
      await screen.findByText("Current Period");
      await screen.findByText("Due");

      expect(notice()).toBeInTheDocument();
    },
  );

  // Another invoice of the company, a late one for example, is open all the time.
  describe("beside another open invoice", () => {
    const TEAM = { plan: "team", plan_v2: "team" };
    const BUSINESS = { plan: "business", plan_v2: "business" };
    const PAID = [invoice("in_1", "paid"), invoice("in_other", "open")];
    const WAITS = [invoice("in_1", "open"), invoice("in_other", "open")];
    const openWith = async (overview, invoices) => {
      serverSays(overview, invoices);
      render(<BillingPageV2 />);
      await screen.findByText("Invoice History");
      await screen.findAllByText("Due");
    };

    it.each([
      ["plan", {}, BUSINESS],
      [
        "Security Pack",
        { plan: undefined, addon: "security_pack", before: "business" },
        { ...BUSINESS, security_pack_enabled: true },
      ],
    ])("says nothing once the %s is there", async (_name, kept, overview) => {
      keepPayment(kept);
      await openWith(overview, PAID);

      expect(notice()).not.toBeInTheDocument();
      expect(sessionStorage.getItem("payment-at-the-bank")).toBeNull();
    });

    it("finds out by itself that the plan is there", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        keepPayment();
        await openWith(TEAM, WAITS);
        expect(notice()).toBeInTheDocument();

        serverSays(BUSINESS, PAID);
        await act(() => vi.advanceTimersByTimeAsync(31_000));

        expect(notice()).not.toBeInTheDocument();
      } finally {
        vi.useRealTimers();
      }
    });

    it("goes on beside a paid plan when the bought one is not known", async () => {
      keepPayment({ plan: undefined, before: undefined });
      await openWith(TEAM, WAITS);

      expect(notice()).toBeInTheDocument();
      expect(sessionStorage.getItem("payment-at-the-bank")).not.toBeNull();
    });

    // The server names a plan then too, but it is a guess.
    it("goes on while the plan cannot be read", async () => {
      keepPayment();
      await openWith(
        { plan: "free", plan_v2: "developer", amounts_unavailable: true },
        WAITS,
      );

      expect(notice()).toBeInTheDocument();
      expect(sessionStorage.getItem("payment-at-the-bank")).not.toBeNull();
    });
  });

  it("can be closed", async () => {
    keepPayment();
    await openPage();

    fireEvent.click(within(notice()).getByRole("button", { name: "Close" }));

    expect(notice()).not.toBeInTheDocument();
  });
});
