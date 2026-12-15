import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import BillingPage from "../BillingPage";

// Cloud Billing with AI Gateway credits: the Credits column of section 2
// (balance, Add credits, auto-reload status with Edit) and the Credit
// activity tab of section 4 (ledger and statement). The full credits card
// stays for off-cloud and is covered by gateway-credits/__tests__.

const SUMMARY = {
  enabled: true,
  billing_available: true,
  available_usd: "25",
  granted_usd: "40",
  settled_spend_usd: "15",
  pending_settlement_usd: "0",
  min_topup_usd: "10",
  low_balance_threshold_usd: "5",
  auto_reload: { enabled: true, threshold_usd: "10", amount_usd: "50" },
};

const state = vi.hoisted(() => ({
  isCloud: true,
  role: "Owner",
  summary: null,
  budgets: [],
}));

vi.mock("src/sections/gateway/shell/page-status", async (original) => ({
  ...(await original()),
  isGatewayControlHidden: () => false,
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    isCloud: state.isCloud,
    isOSS: !state.isCloud,
    isEE: false,
    isLoading: false,
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { id: "credits-layout-owner", organization_role: state.role },
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/utils/axios", async (original) => {
  const actual = await original();
  return {
    ...actual,
    endpoints: {
      ...actual.endpoints,
      gateway: {
        ...actual.endpoints?.gateway,
        managedCredits:
          actual.endpoints?.gateway?.managedCredits ||
          "/agentcc/managed-credits/",
      },
    },
    default: {
      ...actual.default,
      get: vi.fn(async (url) => {
        if (url === (actual.endpoints?.gateway?.managedCredits || "/agentcc/managed-credits/"))
          return { data: { result: state.summary } };
        if (url === actual.endpoints.settings.v2.billingOverview)
          return {
            data: {
              result: { plan: "team", issue_date: "2027-01-01", total: 29 },
            },
          };
        if (url === actual.endpoints.settings.v2.budgets)
          return { data: { result: { budgets: state.budgets } } };
        return { data: { result: {} } };
      }),
    },
  };
});

vi.mock("../PaymentMethods", () => ({
  default: () => <div>Payment methods</div>,
}));
vi.mock("../BudgetManager", () => ({ default: () => <div>Budgets</div> }));
vi.mock("../gateway-credits/AutoReloadForm", () => ({
  default: () => <div>Auto-reload form</div>,
}));
vi.mock("../gateway-credits/CreditLedger", () => ({
  default: () => <div>Credit ledger grid</div>,
}));
vi.mock("../gateway-credits/CreditStatement", () => ({
  default: () => <div>Monthly statement table</div>,
}));
vi.mock("../gateway-credits/TopUpDialog", () => ({ default: () => null }));

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider
        theme={createTheme({ palette: palette("light"), typography })}
      >
        <MemoryRouter initialEntries={["/dashboard/settings/billing"]}>
          <BillingPage />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("Cloud Billing credits layout", () => {
  beforeEach(() => {
    state.isCloud = true;
    state.role = "Owner";
    state.summary = { ...SUMMARY };
    state.budgets = [];
  });

  it("puts one balance, Add credits and the auto-reload status in the Credits column", async () => {
    renderPage();
    const credits = await screen.findByRole("region", {
      name: "AI Gateway credits",
    });
    expect(credits).toHaveAttribute("id", "ai-gateway-credits");
    expect(
      screen.getByRole("heading", { name: "Credits & spend limit" }),
    ).toBeInTheDocument();

    expect(screen.getAllByText("Available")).toHaveLength(1);
    expect(within(credits).getByText("Available").parentElement).toHaveTextContent(
      "$25.00",
    );
    expect(
      within(credits).getByRole("button", { name: "Add credits" }),
    ).toBeInTheDocument();
    expect(within(credits).getByTestId("auto-reload-status")).toHaveTextContent(
      "Auto-reload on · adds $50.00 when the balance falls below $10.00 · Low-balance alert below $5.00",
    );

    // The ledger and statement are not in the Credits column.
    expect(within(credits).queryByText("Credit ledger grid")).toBeNull();
    expect(screen.queryByText("Auto-reload form")).toBeNull();

    await userEvent.click(
      within(credits).getByRole("button", {
        name: "Edit low balance and auto-reload",
      }),
    );
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Credit settings")).toBeInTheDocument();
    expect(within(dialog).getByText("Auto-reload form")).toBeInTheDocument();
  });

  it("says Auto-reload off when the summary has none saved", async () => {
    state.summary = {
      ...SUMMARY,
      low_balance_threshold_usd: null,
      auto_reload: { enabled: false },
    };
    renderPage();
    expect(await screen.findByTestId("auto-reload-status")).toHaveTextContent(
      "Auto-reload off · No low-balance alert",
    );
  });

  it("shows the ledger and statement in the Credit activity tab", async () => {
    renderPage();
    const invoicesTab = await screen.findByRole("tab", {
      name: "Invoice history",
    });
    expect(invoicesTab).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByText("Credit ledger grid")).toBeNull();

    await userEvent.click(screen.getByRole("tab", { name: "Credit activity" }));
    const panel = screen.getByRole("tabpanel");
    expect(within(panel).getByText("Credit ledger grid")).toBeInTheDocument();
    expect(
      within(panel).getByText("Monthly statement table"),
    ).toBeInTheDocument();
    expect(within(panel).getByText("Credited").parentElement).toHaveTextContent(
      "$40.00",
    );
    // Still one balance on the page.
    expect(screen.getAllByText("Available")).toHaveLength(1);
  });

  it("has no Credits column and no Credit activity tab without credits", async () => {
    state.role = "Member";
    renderPage();
    expect(
      await screen.findByRole("heading", { name: "Invoice history" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("tab")).toBeNull();
    expect(
      screen.getByRole("heading", { name: "Spend limit" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("region", { name: "AI Gateway credits" }),
    ).toBeNull();
    expect(screen.queryByText("Available")).toBeNull();
  });

  it("opens Advanced limits by itself when a total-spend pause budget fired this period", async () => {
    state.budgets = [
      {
        id: "b1",
        scope: "total_spend",
        action: "pause",
        threshold_value: "100.0000",
        last_triggered_period: new Date().toISOString().slice(0, 7),
      },
    ];
    renderPage();
    const toggle = await screen.findByTestId("advanced-limits-toggle");
    await waitFor(() =>
      expect(toggle).toHaveAttribute("aria-expanded", "true"),
    );
    expect(
      screen.getByText(/a spend budget may be pausing usage/),
    ).toBeInTheDocument();

    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
  });

  it("keeps Advanced limits closed when no budget may be pausing usage", async () => {
    state.budgets = [
      {
        id: "b2",
        scope: "total_spend",
        action: "pause",
        threshold_value: "100.0000",
        last_triggered_period: "2020-01",
      },
    ];
    renderPage();
    expect(
      await screen.findByText(/1 usage budget set/),
    ).toBeInTheDocument();
    expect(screen.getByTestId("advanced-limits-toggle")).toHaveAttribute(
      "aria-expanded",
      "false",
    );
  });
});
