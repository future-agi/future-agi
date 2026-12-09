import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";

import SpendLimitPanel from "../SpendLimitPanel";
import PaymentMethods from "../PaymentMethods";
import BillingPageV2 from "../BillingPage";

const state = vi.hoisted(() => ({
  orgLevel: 15,
  get: vi.fn(),
  post: vi.fn(),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: state.orgLevel }),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    role: "workspace_admin",
    user: { organization_role: "Owner" },
  }),
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: vi.fn(),
  };
});

vi.mock("../useCentralBilling", () => ({
  useCentralBilling: () => ({
    isCloud: true,
    creditsAvailable: false,
    isLoading: false,
  }),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => state.get(...args),
    post: (...args) => state.post(...args),
    put: vi.fn(),
    delete: vi.fn(),
  },
  endpoints: {
    stripe: {
      getBillingDetails: "/usage/get-billing-details/",
      updateBillingDetails: "/usage/update-billing-details/",
    },
    settings: {
      v2: {
        billingOverview: "/usage/v2/billing-overview/",
        plansAndAddons: "/usage/v2/plans-and-addons/",
        invoices: "/usage/v2/invoices/",
        invoiceDetail: (id) => `/usage/v2/invoices/${id}/`,
        notifications: "/usage/v2/notifications/",
        budgets: "/usage/v2/budgets/",
        budgetDetail: (id) => `/usage/v2/budgets/${id}/`,
        paymentMethods: "/usage/v2/payment-methods/",
        paymentMethodSetupIntent: "/usage/v2/payment-methods/setup-intent/",
        paymentMethodDefault: (id) =>
          `/usage/v2/payment-methods/${id}/default/`,
        paymentMethodDelete: (id) => `/usage/v2/payment-methods/${id}/`,
      },
    },
  },
}));

const BASE_SETTINGS = {
  hard_cap_usd: 87,
  alert_thresholds: [50, 80, 100],
  log_storage_mode: "off",
  billing_email: "billing@futureagi.com",
  company_name: "Future AGI, Inc.",
  tax_id: "US-123456789",
  address: "548 Market St, San Francisco, CA",
  addons: {
    security_pack: false,
    concurrency_burst_packs: 0,
  },
};

function renderWithQuery(ui) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("Billing spend limit, profile and the plan card", () => {
  let currentSettings;

  beforeEach(() => {
    vi.clearAllMocks();
    state.orgLevel = 15;
    currentSettings = {
      ...BASE_SETTINGS,
      alert_thresholds: [...BASE_SETTINGS.alert_thresholds],
      addons: { ...BASE_SETTINGS.addons },
    };

    state.get.mockImplementation((url) => {
      if (url.includes("get-billing-details")) {
        return Promise.resolve({ data: { result: currentSettings } });
      }
      if (url.includes("payment-methods")) {
        return Promise.resolve({
          data: {
            result: [
              {
                id: "pm_preview_visa_4242",
                brand: "visa",
                last4: "4242",
                exp_month: 9,
                exp_year: 2028,
                is_default: true,
              },
            ],
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    state.post.mockImplementation((url, patch) => {
      if (url.includes("update-billing-details")) {
        currentSettings = {
          ...currentSettings,
          ...patch,
          addons: patch?.addons
            ? { ...currentSettings.addons, ...patch.addons }
            : currentSettings.addons,
        };
        return Promise.resolve({ data: { result: currentSettings } });
      }
      return Promise.resolve({ data: { result: {} } });
    });
  });

  async function openEditLimit() {
    await userEvent.click(await screen.findByTestId("edit-spend-limit-btn"));
    return screen.findByRole("dialog");
  }

  it("shows the server's cap and saves a new one from the Edit limit dialog", async () => {
    renderWithQuery(<SpendLimitPanel />);
    expect(await screen.findByTestId("spend-limit-summary")).toHaveTextContent(
      "$87.00 monthly cap",
    );

    const dialog = await openEditLimit();
    const input = within(dialog).getByTestId("hard-cap-input");
    expect(input).toHaveValue("87");

    await userEvent.clear(input);
    await userEvent.type(input, "250");
    await userEvent.click(within(dialog).getByTestId("save-hard-cap-btn"));

    await waitFor(() => {
      expect(state.post).toHaveBeenCalledWith(
        "/usage/update-billing-details/",
        { hard_cap_usd: 250 },
      );
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Spend limit saved ($250.00 per month)",
      { variant: "success" },
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("stages alert thresholds in the dialog and saves them together", async () => {
    renderWithQuery(<SpendLimitPanel />);
    const dialog = await openEditLimit();
    const chip80 = within(dialog).getByTestId("alert-threshold-80");
    expect(chip80).toHaveAttribute("aria-pressed", "true");

    await userEvent.click(chip80);
    expect(chip80).toHaveAttribute("aria-pressed", "false");
    // Nothing is sent until Save.
    expect(state.post).not.toHaveBeenCalled();

    await userEvent.click(within(dialog).getByTestId("save-hard-cap-btn"));
    await waitFor(() => {
      expect(state.post).toHaveBeenCalledWith(
        "/usage/update-billing-details/",
        { alert_thresholds: [50, 100] },
      );
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith("Spend alerts saved", {
      variant: "success",
    });
  });

  it("says No spend limit set, not a plan default, when the server sends no cap", async () => {
    currentSettings = { billing_email: "billing@acme.test" };
    renderWithQuery(<SpendLimitPanel />);
    expect(await screen.findByText("No spend limit set")).toBeInTheDocument();
    expect(screen.queryByText(/\$87/)).toBeNull();
    expect(screen.queryByText(/\$450/)).toBeNull();
    expect(screen.queryByText(/Alerts at/)).toBeNull();

    const dialog = await openEditLimit();
    expect(within(dialog).getByTestId("hard-cap-input")).toHaveValue("");
    expect(
      within(dialog).getByTestId("alert-threshold-50"),
    ).toHaveAttribute("aria-pressed", "false");
  });

  it("draws this cycle's spend against the cap only when the spend is known", async () => {
    const { unmount } = renderWithQuery(<SpendLimitPanel spend={41} />);
    expect(await screen.findByTestId("spend-limit-summary")).toHaveTextContent(
      "$41.00 of $87.00 used this cycle",
    );
    expect(screen.getByRole("progressbar")).toHaveAttribute(
      "aria-valuenow",
      String(Math.round((41 / 87) * 100)),
    );
    unmount();

    renderWithQuery(<SpendLimitPanel />);
    expect(await screen.findByTestId("spend-limit-summary")).toHaveTextContent(
      "$87.00 monthly cap",
    );
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  it("disables Edit limit for non-admin org members and says why", async () => {
    state.orgLevel = 3;
    renderWithQuery(<SpendLimitPanel />);
    expect(
      await screen.findByText(
        "Only an organization Owner or Admin can change the spend limit.",
      ),
    ).toBeInTheDocument();
    expect(await screen.findByTestId("edit-spend-limit-btn")).toBeDisabled();
  });

  it("edits and saves billing profile details from the payment card", async () => {
    renderWithQuery(<PaymentMethods showBillingProfile />);
    expect(await screen.findByText("Visa •••• 4242")).toBeInTheDocument();
    expect(screen.getByText("Exp 09/2028")).toBeInTheDocument();

    await userEvent.click(screen.getByTestId("edit-billing-details-btn"));
    const dialog = await screen.findByRole("dialog");
    const emailField = within(dialog).getByLabelText("Billing email");
    await userEvent.clear(emailField);
    await userEvent.type(emailField, "finance@futureagi.com");
    await userEvent.click(within(dialog).getByTestId("save-billing-details-btn"));

    await waitFor(() => {
      expect(state.post).toHaveBeenCalledWith(
        "/usage/update-billing-details/",
        expect.objectContaining({
          billing_email: "finance@futureagi.com",
        }),
      );
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith("Billing details updated", {
      variant: "success",
    });
  });

  it("says Not set for billing details the server did not send, never a placeholder", async () => {
    currentSettings = {};
    renderWithQuery(<PaymentMethods showBillingProfile />);
    const profile = await screen.findByTestId("billing-profile-summary");
    await waitFor(() =>
      expect(within(profile).getAllByText("Not set")).toHaveLength(4),
    );
    expect(screen.queryByText("billing@futureagi.com")).toBeNull();
    expect(screen.queryByText("Future AGI, Inc.")).toBeNull();
  });

  function mockTeamPage(overview, plans) {
    state.get.mockImplementation((url) => {
      if (plans && url.includes("plans-and-addons")) {
        return Promise.resolve({ data: { result: plans } });
      }
      if (url.includes("get-billing-details")) {
        return Promise.resolve({ data: { result: currentSettings } });
      }
      if (url.includes("billing-overview")) {
        return Promise.resolve({ data: { result: overview } });
      }
      if (url.includes("/invoices/inv-")) {
        return Promise.resolve({
          data: {
            result: {
              line_items: [
                {
                  line_type: "usage",
                  description: "Observe Traces",
                  quantity: 14.6,
                  unit: "GB",
                  unit_price: 1.0,
                  amount: 14.6,
                },
              ],
            },
          },
        });
      }
      if (url.includes("invoices")) {
        return Promise.resolve({
          data: {
            result: {
              invoices: [
                {
                  id: "inv-paid",
                  invoice_number: "INV-2026-11",
                  period_start: "2026-11-01",
                  period_end: "2026-11-30",
                  plan: "team",
                  total: 70.0,
                  status: "paid",
                },
                {
                  id: "inv-open",
                  invoice_number: "INV-2026-12",
                  period_start: "2026-12-01",
                  period_end: "2026-12-31",
                  plan: "team",
                  total: 29.0,
                  status: "open",
                },
              ],
            },
          },
        });
      }
      if (url.includes("notifications")) {
        return Promise.resolve({ data: { result: { banners: [] } } });
      }
      if (url.includes("budgets")) {
        return Promise.resolve({ data: { result: { budgets: [] } } });
      }
      if (url.includes("payment-methods")) {
        return Promise.resolve({ data: { result: [] } });
      }
      return Promise.resolve({ data: { result: {} } });
    });
  }

  it("shows one honest estimate for a Team plan and invents no runway, minimum or model credits", async () => {
    mockTeamPage({
      plan: "team",
      current_period_start: "2026-12-01",
      current_period_end: "2026-12-31",
      issue_date: "2027-01-01",
      subtotal: 68.42,
      total: 68.42,
      line_items: [{ description: "Observe & Gateway Logs", amount: 13.6 }],
    });
    renderWithQuery(<BillingPageV2 />);

    const estimate = (
      await screen.findByText("Next invoice (estimate)")
    ).parentElement;
    expect(within(estimate).getByText("$68.42")).toBeInTheDocument();
    expect(within(estimate).getByText("Invoice date 1 Jan 2027")).toBeInTheDocument();
    expect(screen.getByTestId("plan-badge")).toHaveTextContent("Team");
    expect(screen.getByText("Current cycle ends 31 Dec 2026")).toBeInTheDocument();

    // None of the invented figures or the runway.
    expect(screen.queryByTestId("cycle-runway-breakdown")).toBeNull();
    expect(screen.queryByText("Monthly minimum")).toBeNull();
    expect(screen.queryByText("Direct model credits")).toBeNull();
    expect(screen.queryByText("Estimated invoice")).toBeNull();
    expect(screen.queryByText("$1.58")).toBeNull();
    expect(screen.queryByText(/elapsed/)).toBeNull();
    expect(screen.queryByText(/Default \$87/)).toBeNull();

    // The breakdown is the server's own line items, behind See breakdown.
    const toggle = screen.getByTestId("see-breakdown-btn");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("Observe & Gateway Logs")).toBeVisible();
  });

  it("keeps paid add-on toggles, log storage and invoice filters off Billing", async () => {
    mockTeamPage({ plan: "business", issue_date: "2027-01-01", total: 150 });
    renderWithQuery(<BillingPageV2 />);
    await screen.findByText("Next invoice (estimate)");
    expect(await screen.findByText("INV-2026-11")).toBeInTheDocument();

    expect(screen.queryByTestId("addon-security-pack-switch")).toBeNull();
    expect(screen.queryByTestId("concurrency-burst-count")).toBeNull();
    expect(screen.queryByTestId("log-storage-mode-off")).toBeNull();
    expect(screen.queryByText("AI Gateway log storage")).toBeNull();
    expect(screen.queryByTestId("invoice-filter-open")).toBeNull();
    // No add-on is claimed (on or off) that the server did not report.
    expect(screen.getByTestId("plan-addons")).toHaveTextContent(
      "Manage add-ons on Plans",
    );
    expect(screen.getByRole("link", { name: "Manage add-ons on Plans" })).toHaveAttribute(
      "href",
      "/dashboard/settings/pricing",
    );
  });

  it("names the Security Pack from the same reply the Plans page reads", async () => {
    // Billing settings say nothing about add-ons; the plans reply says on.
    currentSettings = { hard_cap_usd: 500 };
    mockTeamPage(
      { plan: "business", issue_date: "2027-01-01", total: 400 },
      { current_plan: "business", security_pack_enabled: true },
    );
    renderWithQuery(<BillingPageV2 />);

    await waitFor(() =>
      expect(screen.getByTestId("plan-addons")).toHaveTextContent(
        "Add-ons: Security Pack",
      ),
    );
  });

  it("falls back to the billing settings when the plans reply is silent", async () => {
    currentSettings = { ...BASE_SETTINGS, addons: { security_pack: true } };
    mockTeamPage(
      { plan: "business", issue_date: "2027-01-01", total: 400 },
      { current_plan: "business" },
    );
    renderWithQuery(<BillingPageV2 />);

    await waitFor(() =>
      expect(screen.getByTestId("plan-addons")).toHaveTextContent(
        "Add-ons: Security Pack",
      ),
    );
  });

  it("lets the plans reply win over a stale billing-settings add-on flag", async () => {
    currentSettings = { ...BASE_SETTINGS, addons: { security_pack: true } };
    mockTeamPage(
      { plan: "business", issue_date: "2027-01-01", total: 150 },
      { current_plan: "business", security_pack_enabled: false },
    );
    renderWithQuery(<BillingPageV2 />);

    await screen.findByText("Next invoice (estimate)");
    await waitFor(() =>
      expect(screen.getByTestId("plan-addons")).toHaveTextContent(
        "Manage add-ons on Plans",
      ),
    );
    expect(screen.getByTestId("plan-addons")).not.toHaveTextContent(
      "Security Pack",
    );
  });

  it("quotes the yearly price for an annual plan, as Plans does", async () => {
    mockTeamPage(
      { plan: "business", issue_date: "2027-01-01", total: 150 },
      { current_plan: "business", billing_interval: "annual" },
    );
    renderWithQuery(<BillingPageV2 />);

    expect(await screen.findByText("$1,620/yr")).toBeInTheDocument();
    expect(screen.queryByText("$150/mo")).toBeNull();
  });

  it("opens an invoice's breakdown drawer from its row", async () => {
    mockTeamPage({ plan: "team", issue_date: "2027-01-01", total: 29 });
    renderWithQuery(<BillingPageV2 />);

    const row = (await screen.findByText("INV-2026-12")).closest("tr");
    await userEvent.click(row);
    expect(await screen.findByText("Invoice breakdown")).toBeInTheDocument();
    expect(await screen.findByText("Observe Traces")).toBeInTheDocument();
  });

  it("keeps Usage budgets mounted inside the collapsed Advanced limits", async () => {
    mockTeamPage({ plan: "team", issue_date: "2027-01-01", total: 29 });
    renderWithQuery(<BillingPageV2 />);

    const toggle = await screen.findByTestId("advanced-limits-toggle");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(await screen.findByText("Usage budgets")).toBeInTheDocument();

    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(
      screen.getByRole("link", { name: "AI Gateway budgets →" }),
    ).toHaveAttribute("href", "/dashboard/gateway/budgets");
  });
});
