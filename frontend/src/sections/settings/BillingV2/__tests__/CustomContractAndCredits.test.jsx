import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import CustomContractAndCreditsCard from "../CustomContractAndCreditsCard";
import BillingPageV2 from "../BillingPage";
import PricingPage from "../../PricingV3/PricingPage";

const mockGet = vi.fn();
const mockPost = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
  },
  endpoints: {
    stripe: {
      getBillingDetails: "/usage/get-billing-details/",
    },
    settings: {
      v2: {
        billingOverview: "/usage/v2/billing-overview/",
        usageOverview: "/usage/v2/usage-overview/",
        plansAndAddons: "/usage/v2/plans-and-addons/",
        notifications: "/usage/v2/notifications/",
        invoices: "/usage/v2/invoices/",
        budgets: "/usage/v2/budgets/",
        paymentMethods: "/usage/v2/payment-methods/",
        upgradeToPayg: "/usage/v2/upgrade-to-payg/",
        downgradeToFree: "/usage/v2/downgrade-to-free/",
        addAddon: "/usage/v2/add-addon/",
        removeAddon: "/usage/v2/remove-addon/",
        customBilling: "/usage/custom-billing/",
      },
    },
  },
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));

vi.mock("../PaymentMethods", () => ({
  default: () => <div data-testid="mock-payment-methods" />,
}));
vi.mock("../BudgetManager", () => ({
  default: () => <div data-testid="mock-budget-manager" />,
}));
vi.mock("../SpendLimitPanel", () => ({
  default: () => <div data-testid="mock-spend-limit" />,
}));
vi.mock("../DataRetentionSection", () => ({
  default: () => <div data-testid="mock-data-retention" />,
}));

const STARTUP_CONTRACT = {
  active: true,
  plan_key: "startup",
  plan_display_name: "Startup Plan",
  status: "active",
  billing_cadence: "monthly",
  billing_cycle_months: 1,
  contract_price_usd: 0.0,
  payment_rail: "comped",
  payment_rail_label: "Comped / Startup Program",
  wire_instructions: "",
  contract_start_date: "2026-12-01",
  contract_end_date: "2027-12-01",
  next_invoice_date: null,
  custom_limits: {},
  allow_self_serve_addons: true,
  allow_plan_change: true,
  recent_invoices: [],
};

// The stored balance is still whole; the usage of December takes a part of it.
const STARTUP_SCOPED_CREDITS = {
  month: "2026-12",
  left_in_month_usd: 842.5,
  total_remaining_usd: 1000.0,
  total_monthly_usd: 1000.0,
  grants: [
    {
      id: 1,
      name: "Startup Plan Monthly Credits",
      eligible_categories: ["observe", "evaluate"],
      eligible_category_labels: [
        "Observe — Tracing, Logs & Retention",
        "Evaluate — Evals & LLM Judges",
      ],
      monthly_amount_usd: 1000.0,
      remaining_balance_usd: 1000.0,
      used_in_month_usd: 157.5,
      left_in_month_usd: 842.5,
      rollover_unused: false,
      months_granted: 1,
      total_months: 12,
      next_refill_at: "2027-01-01T00:00:00+00:00",
      expires_at: "2027-12-01T00:00:00+00:00",
    },
  ],
};

const ENTERPRISE_MERCURY_CONTRACT = {
  active: true,
  plan_key: "enterprise",
  plan_display_name: "Enterprise Custom",
  status: "pending_payment",
  billing_cadence: "quarterly",
  billing_cycle_months: 3,
  contract_price_usd: 15000.0,
  payment_rail: "mercury_bank_transfer",
  payment_rail_label: "Direct Bank Transfer (ACH / Wire)",
  wire_instructions:
    "Bank: Example Bank (TEST)\nRouting: 000000001\nAccount: 000000000001\nMemo: ACME-Q4",
  contract_start_date: "2026-10-01",
  contract_end_date: "2027-10-01",
  next_invoice_date: "2027-01-01",
  custom_limits: {
    sandbox_concurrency_limit: 500,
    max_gpus: 64,
    observe_retention_days: 365,
    living_memory_gb: 250,
    mcp_calls_monthly: 5000000,
    workspaces_limit: 50,
    hard_spend_cap_usd: 25000,
  },
  allow_self_serve_addons: true,
  allow_plan_change: false,
  recent_invoices: [
    {
      id: 101,
      invoice_number: "INV-2026-Q4",
      po_number: "PO-9912",
      amount_usd: 15000.0,
      period_start: "2026-10-01",
      period_end: "2026-12-31",
      status: "pending_transfer",
    },
  ],
};

function renderWithQuery(ui) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

beforeEach(() => {
  mockGet.mockReset();
  mockPost.mockReset();
});

describe("CustomContractAndCreditsCard", () => {
  it("renders Startup Plan with $1,000/mo Observe + Evaluate scoped credits", () => {
    render(
      <CustomContractAndCreditsCard
        customContract={STARTUP_CONTRACT}
        scopedCredits={STARTUP_SCOPED_CREDITS}
      />,
    );

    const card = screen.getByTestId("billing-custom-contract-card");
    expect(
      within(card).getByRole("heading", { name: "Startup Plan" }),
    ).toBeInTheDocument();
    expect(within(card).getByText("Active")).toBeInTheDocument();
    expect(
      within(card).getByText("Monthly · Startup Program"),
    ).toBeInTheDocument();
    expect(within(card).getByText("$842.50 / $1,000.00")).toBeInTheDocument();
    expect(
      within(card).getByText("Month 1 of 12 · Resets Jan 1"),
    ).toBeInTheDocument();
    expect(within(card).getByText("left for December")).toBeInTheDocument();
    expect(
      within(card).getByText("Monthly Scoped Credits"),
    ).toBeInTheDocument();
    expect(within(card).getByRole("progressbar")).toHaveAttribute(
      "aria-valuenow",
      "84",
    );
    expect(within(card).getByText("Observe")).toBeInTheDocument();
    expect(within(card).getByText("Evaluate")).toBeInTheDocument();
    expect(
      within(card).getByText(
        /Automatically covers eligible product usage first/i,
      ),
    ).toBeInTheDocument();
  });

  it("says that credits are used up and no longer cover the products", () => {
    const [grant] = STARTUP_SCOPED_CREDITS.grants;
    render(
      <CustomContractAndCreditsCard
        customContract={STARTUP_CONTRACT}
        scopedCredits={{
          ...STARTUP_SCOPED_CREDITS,
          left_in_month_usd: 0,
          grants: [{ ...grant, used_in_month_usd: 1000, left_in_month_usd: 0 }],
        }}
      />,
    );

    expect(screen.getByText("$0.00 / $1,000.00")).toBeInTheDocument();
    expect(screen.getByRole("progressbar")).toHaveAttribute(
      "aria-valuenow",
      "0",
    );
    expect(
      screen.getByText(
        "Used up for December. More use of these products is not covered by these credits.",
      ),
    ).toBeInTheDocument();
  });

  it("says that new credits inside the month still count for its bill", () => {
    const [grant] = STARTUP_SCOPED_CREDITS.grants;
    render(
      <CustomContractAndCreditsCard
        customContract={STARTUP_CONTRACT}
        scopedCredits={{
          ...STARTUP_SCOPED_CREDITS,
          month: "2027-01",
          left_in_month_usd: 0,
          grants: [
            {
              ...grant,
              left_in_month_usd: 0,
              next_refill_at: "2027-01-25T09:00:00+00:00",
            },
          ],
        }}
      />,
    );
    expect(
      screen.getByText(
        "Month 1 of 12 · Resets Jan 25, still for the bill of January",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Used up for now. New credits come on Jan 25."),
    ).toBeInTheDocument();
  });

  it.each([false, true])(
    "does not say how much is left when the server does not (compact: %s)",
    (compact) => {
      const { month: _, ...stored } = STARTUP_SCOPED_CREDITS;
      render(
        <CustomContractAndCreditsCard
          customContract={STARTUP_CONTRACT}
          scopedCredits={stored}
          compact={compact}
        />,
      );

      expect(screen.getByText("each month")).toBeInTheDocument();
      expect(screen.queryByText(/ left for|842/)).toBeNull();
      expect(screen.queryByRole("progressbar")).toBeNull();
      const link = screen.queryByRole("link", {
        name: "See what is left this month",
      });
      if (compact)
        expect(link).toHaveAttribute("href", "/dashboard/settings/billing");
      else expect(link).toBeNull();
    },
  );

  describe("the one-time credit of a startup", () => {
    const show = (left, props) => {
      const grant = {
        id: 2,
        name: "Startup Plan Credits",
        grant_cadence: "one_time",
        grant_amount_usd: 1000,
        monthly_amount_usd: 1000,
        left_in_month_usd: left,
        eligible_categories: ["observe", "evaluate"],
        next_refill_at: null,
        // The credit outlasts the programme, for the bill of its last month.
        expires_at: "2028-01-06T00:00:00+00:00",
      };
      render(
        <CustomContractAndCreditsCard
          customContract={{
            ...STARTUP_CONTRACT,
            contract_end_date: "2027-12-01",
          }}
          scopedCredits={{
            month: left === undefined ? undefined : "2027-01",
            left_in_month_usd: left,
            total_monthly_usd: 1000,
            grants: [grant],
          }}
          {...props}
        />,
      );
      return screen.getByTestId("scoped-credits-panel");
    };

    it("is left until the programme ends, not for a month", () => {
      const panel = show(911);
      expect(within(panel).getByText("Startup credit")).toBeInTheDocument();
      expect(panel).toHaveTextContent(
        "$911.00 / $1,000.00 left until Dec 1, 2027",
      );
      expect(panel.textContent).not.toMatch(/month|January/i);
    });

    it("is used up for good", () => {
      const panel = show(0);
      expect(panel).toHaveTextContent(
        "Used up. More use of these products is not covered by these credits.",
      );
      expect(panel.textContent).not.toMatch(/month|January/i);
    });

    it("is given upfront on the pricing page", () => {
      const panel = show(undefined, { compact: true });
      expect(panel).toHaveTextContent("$1,000.00 upfront");
      expect(
        within(panel).getByRole("link", { name: "See what is left" }),
      ).toBeInTheDocument();
      expect(panel.textContent).not.toMatch(/month/i);
      const banner = screen.getByTestId("pricing-custom-contract-banner");
      expect(within(banner).getByText("Startup Program")).toBeInTheDocument();
      expect(banner.textContent).not.toMatch(/Monthly/i);
    });

    it("does not show Monthly in the card header for a one-time startup credit", () => {
      show(911);
      const card = screen.getByTestId("billing-custom-contract-card");
      expect(within(card).getByText("Startup Program")).toBeInTheDocument();
      expect(card.textContent).not.toMatch(/Monthly\s*·\s*Startup Program/i);
      expect(card.textContent).not.toMatch(/\bMonthly\b/);
    });
  });

  it("adds up what is left of two grants, and names the contract once", () => {
    const [grant] = STARTUP_SCOPED_CREDITS.grants;
    render(
      <CustomContractAndCreditsCard
        customContract={STARTUP_CONTRACT}
        scopedCredits={{
          ...STARTUP_SCOPED_CREDITS,
          left_in_month_usd: 942.5,
          total_monthly_usd: 1100,
          grants: [
            grant,
            {
              id: 2,
              name: "Sandboxes",
              monthly_amount_usd: 100,
              remaining_balance_usd: 100,
              left_in_month_usd: 100,
            },
          ],
        }}
      />,
    );

    expect(screen.getByText("Total: $942.50 / $1,100.00")).toBeInTheDocument();
    expect(screen.getAllByText("Startup Plan")).toHaveLength(1);
  });

  it("renders Enterprise Custom quarterly Direct Bank Transfer, wire instructions, invoice, and custom limits", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    render(
      <CustomContractAndCreditsCard
        customContract={ENTERPRISE_MERCURY_CONTRACT}
        scopedCredits={{ grants: [] }}
      />,
    );

    const card = screen.getByTestId("billing-custom-contract-card");
    expect(
      within(card).getByRole("heading", { name: "Enterprise Custom" }),
    ).toBeInTheDocument();
    expect(within(card).getByText("Pending Bank Transfer")).toBeInTheDocument();
    expect(
      within(card).getByText(
        "Billed quarterly (every 3 months) · Direct Bank Transfer (ACH / Wire)",
      ),
    ).toBeInTheDocument();

    // Wire instructions + copy action
    expect(screen.getByTestId("wire-instructions-block")).toHaveTextContent(
      "Routing: 000000001",
    );
    await user.click(screen.getByTestId("copy-wire-instructions"));
    expect(writeText).toHaveBeenCalledWith(
      ENTERPRISE_MERCURY_CONTRACT.wire_instructions,
    );

    // Recent invoices table
    const table = screen.getByTestId("custom-contract-invoices-table");
    expect(within(table).getByText("INV-2026-Q4")).toBeInTheDocument();
    expect(within(table).getByText("PO-9912")).toBeInTheDocument();
    expect(within(table).getByText("Pending Transfer")).toBeInTheDocument();

    // Custom limits grid
    const limits = screen.getByTestId("custom-limits-grid");
    expect(within(limits).getByText("Sandbox concurrency")).toBeInTheDocument();
    expect(within(limits).getByText("500")).toBeInTheDocument();
    expect(within(limits).getByText("Max GPUs")).toBeInTheDocument();
    expect(within(limits).getByText("64")).toBeInTheDocument();
    expect(within(limits).getByText("365 days")).toBeInTheDocument();
    expect(within(limits).getByText("250 GB")).toBeInTheDocument();
    expect(within(limits).getByText("$25,000.00")).toBeInTheDocument();
  });

  it.each([false, true])(
    "does not promise that the contract spend cap stops usage (compact: %s)",
    (compact) => {
      render(
        <CustomContractAndCreditsCard
          customContract={ENTERPRISE_MERCURY_CONTRACT}
          compact={compact}
        />,
      );

      const limits = screen.getByTestId("custom-limits-grid");
      expect(limits).toHaveTextContent("Contract spend cap");
      expect(limits).not.toHaveTextContent(/hard/i);
      expect(limits).toHaveTextContent(
        "When monthly usage reaches this contract cap, metered usage pauses automatically and organization Owners and Admins are notified by email.",
      );
    },
  );

  it("says nothing about a spend cap when the contract has none", () => {
    render(
      <CustomContractAndCreditsCard
        customContract={{
          ...ENTERPRISE_MERCURY_CONTRACT,
          custom_limits: { workspaces_limit: 50 },
        }}
      />,
    );

    expect(screen.getByTestId("custom-limits-grid")).not.toHaveTextContent(
      /spend/i,
    );
  });
});

describe("BillingPage & PricingPage integration with Custom Contracts & Scoped Credits", () => {
  it("shows CustomContractAndCreditsCard at the top of BillingPage for Startup Plan", async () => {
    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/billing-overview/") {
        return Promise.resolve({
          data: {
            result: {
              plan: "startup",
              total: 0,
              line_items: [],
              custom_contract: STARTUP_CONTRACT,
              scoped_credits: STARTUP_SCOPED_CREDITS,
            },
          },
        });
      }
      if (url === "/usage/v2/notifications/") {
        return Promise.resolve({ data: { result: { banners: [] } } });
      }
      if (url === "/usage/v2/invoices/") {
        return Promise.resolve({ data: { result: { invoices: [] } } });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    renderWithQuery(<BillingPageV2 />);

    const card = await screen.findByTestId("billing-custom-contract-card");
    expect(within(card).getByText("$842.50 / $1,000.00")).toBeInTheDocument();
    expect(within(card).getByText("Observe")).toBeInTheDocument();
    expect(within(card).getByText("Evaluate")).toBeInTheDocument();
  });

  it("shows compact Startup Plan banner on PricingPage while keeping self-serve plans & add-ons active", async () => {
    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/plans-and-addons/") {
        return Promise.resolve({
          data: {
            result: {
              current_plan: "startup",
              billing_interval: "monthly",
              security_pack_enabled: false,
              custom_contract: STARTUP_CONTRACT,
              // This reply knows nothing of the usage of the month.
              scoped_credits: { ...STARTUP_SCOPED_CREDITS, month: undefined },
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    renderWithQuery(<PricingPage />);

    const banner = await screen.findByTestId("pricing-custom-contract-banner");
    expect(
      within(banner).getByRole("heading", {
        name: "You are on the Startup Plan",
      }),
    ).toBeInTheDocument();
    expect(within(banner).getByText("$1,000.00")).toBeInTheDocument();
    expect(within(banner).getByText("each month")).toBeInTheDocument();

    // Plan tiers and self-serve add-ons remain active!
    expect(screen.getByTestId("pricing-tiers")).toBeInTheDocument();
    expect(screen.getByTestId("plans-addons")).toBeInTheDocument();
  });

  it("shows Enterprise Custom banner on PricingPage and keeps self-serve Add-ons active when server sets allow_self_serve_addons=true", async () => {
    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/plans-and-addons/") {
        return Promise.resolve({
          data: {
            result: {
              current_plan: "enterprise",
              plan_change_locked: false,
              allow_plan_change: false,
              allow_self_serve_addons: true,
              plan_change_locked_reason:
                "Managed by custom enterprise contract.",
              custom_contract: {
                ...ENTERPRISE_MERCURY_CONTRACT,
                status: "active",
              },
              scoped_credits: { grants: [] },
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    renderWithQuery(<PricingPage />);

    const banner = await screen.findByTestId("pricing-custom-contract-banner");
    expect(
      within(banner).getByRole("heading", {
        name: "You are on Enterprise Custom",
      }),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("pricing-tiers")).not.toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByTestId("plans-addons")).toBeInTheDocument();
    });
  });

  it("hides both self-serve plans and add-ons when server returns allow_plan_change=false and allow_self_serve_addons=false", async () => {
    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/plans-and-addons/") {
        return Promise.resolve({
          data: {
            result: {
              current_plan: "enterprise",
              is_custom_pricing: false,
              plan_change_locked: false,
              plan_change_locked_reason: null,
              allow_plan_change: false,
              allow_self_serve_addons: false,
              custom_contract: {
                ...ENTERPRISE_MERCURY_CONTRACT,
                status: "active",
                allow_plan_change: false,
                allow_self_serve_addons: false,
              },
              scoped_credits: { grants: [] },
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    renderWithQuery(<PricingPage />);

    expect(
      await screen.findByTestId("pricing-custom-contract-banner"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("pricing-tiers")).not.toBeInTheDocument();
    expect(screen.queryByTestId("plans-addons")).not.toBeInTheDocument();
    expect(
      screen.getByText(
        "Plan changes are managed under your custom billing contract.",
      ),
    ).toBeInTheDocument();
  });

  it("keeps marketplace plan_change_locked locked even if custom_contract.allow_plan_change is true", async () => {
    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/plans-and-addons/") {
        return Promise.resolve({
          data: {
            result: {
              current_plan: "business",
              is_custom_pricing: false,
              plan_change_locked: true,
              plan_change_locked_reason: "Managed by AWS Marketplace.",
              allow_plan_change: true,
              allow_self_serve_addons: true,
              custom_contract: {
                ...STARTUP_CONTRACT,
                allow_plan_change: true,
                allow_self_serve_addons: true,
              },
              scoped_credits: { grants: [] },
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    renderWithQuery(<PricingPage />);

    expect(
      await screen.findByText("Managed by AWS Marketplace."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("pricing-tiers")).not.toBeInTheDocument();
    expect(screen.queryByTestId("plans-addons")).not.toBeInTheDocument();
  });

  it("rounds 6-decimal scoped-credit balances to 2 decimals, labels gateway_mcp/deployments/sent, and hides non-allowlisted custom_limits", () => {
    render(
      <CustomContractAndCreditsCard
        customContract={{
          ...ENTERPRISE_MERCURY_CONTRACT,
          status: "active",
          custom_limits: {
            max_gpus: 16,
            internal_margin_note: "ops-only text",
          },
          recent_invoices: [
            {
              id: 202,
              invoice_number: "INV-2026-12",
              amount_usd: "1234.5678",
              status: "sent",
            },
          ],
        }}
        scopedCredits={{
          month: "2026-12",
          left_in_month_usd: 987.654321,
          total_monthly_usd: 1000,
          grants: [
            {
              id: 1,
              name: "Startup Plan Monthly Credits",
              eligible_categories: ["observe", "gateway_mcp", "deployments"],
              monthly_amount_usd: 1000,
              left_in_month_usd: 987.654321,
            },
          ],
        }}
      />,
    );

    const card = screen.getByTestId("billing-custom-contract-card");
    expect(within(card).getByText("$987.65 / $1,000.00")).toBeInTheDocument();
    expect(within(card).queryByText(/987\.654321/)).not.toBeInTheDocument();
    expect(within(card).getByText("Gateway & MCP")).toBeInTheDocument();
    expect(within(card).getByText("Deployments")).toBeInTheDocument();
    expect(within(card).getByText("Sent")).toBeInTheDocument();
    expect(within(card).getByText("$1,234.57")).toBeInTheDocument();
    expect(within(card).getByText("Max GPUs")).toBeInTheDocument();
    expect(
      within(card).queryByText("Internal Margin Note"),
    ).not.toBeInTheDocument();
    expect(within(card).queryByText("ops-only text")).not.toBeInTheDocument();
  });

  it("shows status suffix and hides headline/price for canceled and paused contracts", () => {
    const { rerender } = render(
      <CustomContractAndCreditsCard
        compact
        customContract={{
          ...ENTERPRISE_MERCURY_CONTRACT,
          active: false,
          status: "canceled",
          plan_display_name: "Acme Enterprise",
          contract_price_usd: 60000,
        }}
        scopedCredits={null}
      />,
    );

    const banner = screen.getByTestId("pricing-custom-contract-banner");
    expect(
      within(banner).getByRole("heading", {
        name: "Acme Enterprise (Canceled)",
      }),
    ).toBeInTheDocument();
    expect(within(banner).queryByText("$60,000.00")).not.toBeInTheDocument();

    rerender(
      <CustomContractAndCreditsCard
        compact
        customContract={{
          ...ENTERPRISE_MERCURY_CONTRACT,
          active: false,
          status: "paused",
          plan_display_name: "Acme Enterprise",
          contract_price_usd: 60000,
        }}
        scopedCredits={null}
      />,
    );
    expect(
      within(banner).getByRole("heading", { name: "Acme Enterprise (Paused)" }),
    ).toBeInTheDocument();
    expect(within(banner).queryByText("$60,000.00")).not.toBeInTheDocument();
  });

  it("shows ErrorState when /usage/custom-billing/ fails with 500 on BillingPage", async () => {
    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/billing-overview/") {
        return Promise.resolve({
          data: { result: { plan: "team", total: 29, line_items: [] } },
        });
      }
      if (url === "/usage/custom-billing/") {
        return Promise.reject({ response: { status: 500 } });
      }
      if (url === "/usage/v2/notifications/") {
        return Promise.resolve({ data: { result: { banners: [] } } });
      }
      if (url === "/usage/v2/invoices/") {
        return Promise.resolve({ data: { result: { invoices: [] } } });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    renderWithQuery(<BillingPageV2 />);
    expect(
      await screen.findByText("Unable to load custom contract details"),
    ).toBeInTheDocument();
  });

  it("never shows an expired contract as Active on CustomContractAndCreditsCard or PricingPage", async () => {
    const EXPIRED_CONTRACT = {
      ...ENTERPRISE_MERCURY_CONTRACT,
      active: false,
      expired: true,
      status: "active", // even if stale raw DB status arrives, expired flag wins
      plan_display_name: "Initech Enterprise",
      contract_price_usd: 11250,
      contract_end_date: "2026-12-09",
    };

    const { unmount } = renderWithQuery(
      <CustomContractAndCreditsCard
        customContract={EXPIRED_CONTRACT}
        scopedCredits={{ grants: [] }}
      />,
    );

    const card = screen.getByTestId("billing-custom-contract-card");
    expect(within(card).getByText("Expired")).toBeInTheDocument();
    expect(within(card).queryByText("Active")).not.toBeInTheDocument();
    expect(within(card).getByText("Contract ended")).toBeInTheDocument();
    expect(within(card).queryByText("Contract ends")).not.toBeInTheDocument();
    expect(within(card).queryByText("$11,250.00")).not.toBeInTheDocument();
    unmount();

    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/plans-and-addons/") {
        return Promise.resolve({
          data: {
            result: {
              current_plan: "developer",
              billing_interval: "monthly",
              custom_contract: EXPIRED_CONTRACT,
              scoped_credits: { grants: [] },
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    renderWithQuery(<PricingPage />);

    expect(await screen.findByTestId("pricing-tiers")).toBeInTheDocument();
    expect(
      screen.queryByTestId("pricing-custom-contract-banner"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/Initech Enterprise/)).not.toBeInTheDocument();
  });

  it("renders canonical bank_transfer payment rail and non-monthly grant cadences cleanly", () => {
    render(
      <CustomContractAndCreditsCard
        customContract={{
          active: true,
          plan_key: "enterprise",
          plan_display_name: "Enterprise Custom",
          status: "active",
          billing_cadence: "annual",
          billing_cycle_months: 12,
          contract_price_usd: 48000,
          payment_rail: "bank_transfer",
          wire_instructions:
            "Bank: Example Bank\nRouting: 123456789\nMemo: ORG-42",
          recent_invoices: [
            {
              invoice_number: "CTR-ORG42-20270101",
              amount_usd: 48000,
              status: "pending_transfer",
              payment_rail: "bank_transfer",
              bank_transfer_reference: "WIRE-2027-01",
              period_start: "2027-01-01",
              period_end: "2027-12-31",
            },
          ],
        }}
        scopedCredits={{
          grants: [
            {
              id: 101,
              name: "Quarterly Observe Credits",
              grant_cadence: "quarterly",
              grant_amount_usd: 3000,
              monthly_amount_usd: 3000,
              remaining_balance_usd: 3000,
              eligible_categories: ["observe"],
            },
            {
              id: 102,
              name: "Annual Platform Upfront Credits",
              grant_cadence: "one_time",
              grant_amount_usd: 15000,
              monthly_amount_usd: 15000,
              remaining_balance_usd: 15000,
              eligible_categories: ["all"],
            },
          ],
        }}
      />,
    );

    const card = screen.getByTestId("billing-custom-contract-card");
    expect(
      within(card).getByText(
        "Billed annually (every 12 months) · Bank Transfer",
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId("bank-transfer-section")).toHaveTextContent(
      "Bank Transfer (ACH / Wire)",
    );
    expect(screen.getByTestId("wire-instructions-block")).toHaveTextContent(
      "Routing: 123456789",
    );
    expect(screen.getByTestId("scoped-credit-grant-101")).toHaveTextContent(
      "$3,000.00 each quarter",
    );
    expect(screen.getByTestId("scoped-credit-grant-102")).toHaveTextContent(
      "$15,000.00 upfront",
    );
    expect(screen.getByText("Scoped Credits")).toBeInTheDocument();
    expect(
      screen.getByTestId("custom-contract-invoices-table"),
    ).toHaveTextContent("Pending Transfer");
  });
});

describe("the bank transfer section", () => {
  const CONTRACT = {
    active: true,
    status: "active",
    plan_key: "enterprise",
    plan_display_name: "Enterprise",
    payment_rail: "bank_transfer",
    billing_cadence: "monthly",
    contract_price_usd: 5000,
    wire_instructions: "",
    recent_invoices: [],
  };
  const show = (contract) =>
    render(
      <CustomContractAndCreditsCard
        customContract={{ ...CONTRACT, ...contract }}
        scopedCredits={null}
      />,
    );
  const invoice = (fields) => ({
    invoice_number: "INV-2",
    amount_usd: 5000,
    status: "pending_transfer",
    ...fields,
  });

  it("is not there with nothing to say", () => {
    show({ recent_invoices: [invoice({ status: "paid" })] });
    expect(screen.queryByTestId("bank-transfer-section")).toBeNull();
    expect(screen.queryByText(/Bank Transfer \(ACH/)).toBeNull();
  });

  it("names due date and reference, and whom to ask for the bank details", () => {
    show({
      recent_invoices: [
        invoice({ invoice_number: "INV-3", due_date: "2027-02-10" }),
        invoice({
          due_date: "2027-01-10",
          bank_transfer_reference: "REF-EXAMPLE",
        }),
      ],
    });
    const open = screen.getByTestId("open-transfer");
    expect(open).toHaveTextContent("INV-2");
    expect(open).toHaveTextContent("Jan 10, 2027");
    expect(open).toHaveTextContent("REF-EXAMPLE");
    expect(screen.getByTestId("bank-transfer-section")).toHaveTextContent(
      "Contact your account team for the bank details.",
    );
    const table = screen.getByTestId("custom-contract-invoices-table");
    expect(table).toHaveTextContent("Due");
    expect(table).toHaveTextContent("Payment reference");
    expect(table).toHaveTextContent("Feb 10, 2027");
  });
});
