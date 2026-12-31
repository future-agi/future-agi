import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import BillingPageV2, { billingPlanPriceLabel } from "../BillingPage";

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
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("src/pages/dashboard/settings/stripeVariables", () => ({
  stripePromise: Promise.resolve({}),
}));

describe("the browser tab of the billing page", () => {
  beforeEach(() => {
    document.title = "Another page";
  });

  it.each([
    ["while it loads", () => new Promise(() => {})],
    ["once it is read", () => Promise.resolve({ data: { result: {} } })],
    ["when it cannot be read", () => Promise.reject(new Error("down"))],
  ])("says Billing %s", async (_, reply) => {
    mockGet.mockImplementation(reply);
    render(<BillingPageV2 />);

    await waitFor(() => expect(document.title).toBe("Billing"));
  });
});

describe("the only card, on the billing page", () => {
  it.each([
    ["team", "Add another card first"],
    ["free", "Remove Payment Method?"],
  ])("on the %s plan its dialog says %s", async (plan, title) => {
    const card = { id: "pm_1", brand: "visa", last4: "4242", is_default: true };
    mockGet.mockImplementation((url) =>
      Promise.resolve({
        data: {
          result: url.includes("payment-methods")
            ? [card]
            : { plan, line_items: [] },
        },
      }),
    );
    render(<BillingPageV2 />);
    const remove = await screen.findByTitle("Remove card");
    await waitFor(() => expect(remove).toBeEnabled());
    remove.click();

    expect(await screen.findByText(title)).toBeInTheDocument();
  });
});

describe("the price of the plan", () => {
  const BUSINESS = {
    plan_display_name: "Business",
    plan_fee_interval_usd: 150,
    billing_interval: "month",
  };

  it("names a full month while the running one is only a part", () => {
    expect(
      billingPlanPriceLabel({ ...BUSINESS, plan_minimum_prorated: true }),
    ).toBe(
      "Business plan: $150.00/mo, includes $150.00 of platform usage each full month",
    );
    expect(billingPlanPriceLabel(BUSINESS)).toBe(
      "Business plan: $150.00/mo, includes $150.00 of platform usage each month",
    );
  });
});
