import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";
import BillingPage from "../BillingPage";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: (...args) => mocks.get(...args) },
}));
vi.mock("../useCentralBilling", () => ({
  useCentralBilling: () => ({ platformWalletAvailable: false }),
}));
vi.mock("../AutoReloadSettingsCard", () => ({ default: () => null }));
vi.mock("../SpendLimitCard", () => ({ default: () => null }));
vi.mock("../BudgetManager", () => ({ default: () => null }));
vi.mock("../DataRetentionSection", () => ({ default: () => null }));
vi.mock("../PaymentMethods", () => ({ default: () => null }));
vi.mock("../BillingDetails", () => ({ default: () => null }));

const LAST_MONTH = [
  {
    line_type: "usage",
    dimension: "storage",
    description: "Storage: 75.0 GB (2026-11)",
    amount: 50,
  },
];
const TEAM = {
  plan: "team",
  period: "2026-12",
  is_pricing_v2: true,
  plan_minimum_usd: 29,
  platform_fee: 0,
  eligible_usage_usd: 40,
  net_eligible_usage_usd: 40,
  passthrough_usage_usd: 5,
  total: 45,
  line_items: LAST_MONTH,
};
const usage = (dimension, amount) => ({
  line_type: "usage",
  dimension,
  description: `${dimension}: 10.00 unit (2026-11)`,
  quantity: "10.00000000",
  unit: "unit",
  unit_price: "0.10000000",
  amount,
});

let overview;
let lines;
beforeEach(() => {
  overview = TEAM;
  lines = [];
  mocks.get.mockReset();
  mocks.get.mockImplementation(async (url) => {
    const result = url.includes("billing-overview")
      ? overview
      : url.includes("/invoices/inv-1")
        ? { line_items: lines }
        : url.includes("invoices")
          ? {
              invoices: [
                {
                  id: "inv-1",
                  period_start: "2026-11-01",
                  period_end: "2026-11-30",
                  plan: "team",
                  total: 12.5,
                  status: "paid",
                },
              ],
            }
          : {};
    return { data: { result } };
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

describe("the statement on Billing", () => {
  it("shows lines that add up to the total, not last month's older meters", async () => {
    show();
    expect(await screen.findByTestId("statement-total-due")).toHaveTextContent(
      "$45.00",
    );
    expect(screen.getByTestId("statement-total-eligible")).toHaveTextContent(
      "$40.00",
    );
    expect(screen.getByTestId("statement-total-passthrough")).toHaveTextContent(
      "$5.00",
    );
    expect(screen.queryByText(/^Storage/)).toBeNull();
    expect(
      screen.getByRole("link", { name: "See usage by family" }),
    ).toHaveAttribute("href", "/dashboard/settings/usage-summary");
  });

  it("keeps the lines of an older plan", async () => {
    overview = { plan: "boost", total: 300, line_items: LAST_MONTH };
    show();
    expect(await screen.findByText(/^Storage/)).toBeInTheDocument();
    expect(screen.queryByTestId("statement-totals")).toBeNull();
  });

  it("groups an issued invoice's usage in families that open to its lines", async () => {
    lines = [
      usage("sandbox_vcpu_hours", "4.50000000"),
      usage("deployment_vcpu_hours", "3.00000000"),
      usage("model_passthrough_usd", "7.00000000"),
      {
        line_type: "credit",
        dimension: null,
        description: "Credits applied",
        amount: "-2.00000000",
      },
    ];
    show();
    fireEvent.click(await screen.findByTestId("invoice-plan-inv-1"));
    expect(
      await screen.findByTestId("invoice-family-compute"),
    ).toHaveTextContent("$7.50");
    expect(
      screen.getByTestId("invoice-family-vendor_passthrough"),
    ).toHaveTextContent("Billed at upstream cost (0% markup)");
    expect(screen.getByText("Credits applied")).toBeInTheDocument();
    expect(screen.getByText("-$2.00")).toBeInTheDocument();
    expect(screen.getByTestId("invoice-total-inv-1")).toHaveTextContent(
      "Total$12.50",
    );
    expect(screen.queryByText(/^Sandbox Compute/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Show Compute lines" }));
    expect(screen.getByText(/^Sandbox Compute/)).toBeInTheDocument();
    expect(screen.getByText(/^Deployment Compute/)).toBeInTheDocument();
  });
});
