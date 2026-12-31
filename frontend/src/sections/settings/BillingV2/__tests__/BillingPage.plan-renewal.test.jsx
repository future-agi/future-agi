import { describe, expect, it, vi } from "vitest";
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

async function openWith(renewsOn) {
  const overview = { plan: "team", line_items: [], plan_renews_on: renewsOn };
  mockGet.mockImplementation((url) =>
    Promise.resolve({
      data: { result: url === "/usage/v2/billing-overview/" ? overview : {} },
    }),
  );
  render(<BillingPageV2 />);
  await screen.findByText("Current Period");
}

describe("when the plan renews, on the billing page", () => {
  it("names the day the server sends", async () => {
    await openWith("2028-01-01");

    expect(screen.getByText("Renews Jan 1, 2028")).toBeInTheDocument();
  });

  it.each([null, undefined])("says nothing without a day (%s)", async (day) => {
    await openWith(day);

    expect(screen.queryByText(/^Renews/)).not.toBeInTheDocument();
  });
});
