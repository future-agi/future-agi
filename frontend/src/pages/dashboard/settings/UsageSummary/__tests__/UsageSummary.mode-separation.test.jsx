import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import UsageSummary from "../UsageSummary";

const mockUseCentralBilling = vi.fn();
const mockGet = vi.fn();

vi.mock("react-helmet-async", () => ({
  Helmet: () => null,
}));

vi.mock("src/sections/settings/BillingV2/useCentralBilling", () => ({
  useCentralBilling: () => mockUseCentralBilling(),
}));

vi.mock("../../organization-settings-landing", () => ({
  useOrganizationSettingsLanding: () => "/dashboard/settings/org-settings",
}));

vi.mock("src/sections/settings/UsageSummaryV2/GatewayUsageSplit", () => ({
  default: () => (
    <div data-testid="gateway-usage-split">
      Gateway usage split (usage only)
    </div>
  ),
}));

vi.mock("src/sections/settings/UsageSummaryV2/UsageChart", () => ({
  default: () => null,
}));

vi.mock("src/sections/settings/UsageSummaryV2/WorkspaceBreakdown", () => ({
  default: () => null,
}));

vi.mock("src/sections/settings/UsageSummaryV2/SimulationRunLimitCard", () => ({
  default: () => null,
}));

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args) },
  endpoints: {
    settings: {
      v2: {
        usageOverview: "/usage/v2/usage-overview/",
        usageTimeSeries: "/usage/v2/usage-time-series/",
        usageWorkspaceBreakdown: "/usage/v2/usage-workspace-breakdown/",
        notifications: "/usage/v2/notifications/",
      },
    },
  },
}));

vi.mock("src/utils/format-number", () => ({
  fCurrency: (val) => `$${Number(val || 0).toFixed(2)}`,
  fUsage: (val, unit) => `${Number(val || 0).toLocaleString()} ${unit}`,
}));

function renderPage() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <UsageSummary />
    </QueryClientProvider>,
  );
}

describe("UsageSummary OSS usage-only vs hosted plan and credit-terms links", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows usage only in OSS mode without cloud plan offers or a second price table", () => {
    mockUseCentralBilling.mockReturnValue({
      isCloud: false,
      credits: { balance_usd: 0 },
      creditsAvailable: true,
      creditsError: false,
      retryCredits: vi.fn(),
      creditsRetrying: false,
      isLoading: false,
    });

    renderPage();

    expect(
      screen.getByRole("heading", { name: "Usage summary" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("gateway-usage-split")).toBeInTheDocument();
    expect(
      screen.queryByTestId("usage-plan-and-credit-links"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/Choose your tier/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Upgrade to Team/i)).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("platform-rate-card-table"),
    ).not.toBeInTheDocument();
  });

  it("links to the account plan and credit terms in hosted mode instead of rendering a duplicate cloud price table", async () => {
    mockUseCentralBilling.mockReturnValue({
      isCloud: true,
      credits: { balance_usd: 20 },
      creditsAvailable: true,
      creditsError: false,
      retryCredits: vi.fn(),
      creditsRetrying: false,
      isLoading: false,
    });

    mockGet.mockImplementation((url) => {
      if (url.includes("usage-overview")) {
        return Promise.resolve({
          data: {
            result: {
              plan: "team",
              plan_display_name: "Team",
              billing_period_start: "2026-12-01",
              billing_period_end: "2026-12-31",
              total_with_platform: 29,
              dimensions: [],
            },
          },
        });
      }
      if (url.includes("notifications")) {
        return Promise.resolve({ data: { result: { banners: [] } } });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    renderPage();

    const links = await screen.findByTestId("usage-plan-and-credit-links");
    const planLink = within(links).getByRole("link", {
      name: "View plan & rates",
    });
    const creditLink = within(links).getByRole("link", {
      name: "Credits & billing terms",
    });

    expect(planLink).toHaveAttribute("href", "/dashboard/settings/pricing");
    expect(creditLink).toHaveAttribute("href", "/dashboard/settings/billing");
    expect(screen.queryByText(/Choose your tier/i)).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("platform-rate-card-table"),
    ).not.toBeInTheDocument();
  });

  it("labels the billing link as Contract & credit terms in hosted mode when a custom contract is active", async () => {
    mockUseCentralBilling.mockReturnValue({
      isCloud: true,
      credits: { balance_usd: 500 },
      creditsAvailable: true,
      creditsError: false,
      retryCredits: vi.fn(),
      creditsRetrying: false,
      isLoading: false,
    });

    mockGet.mockImplementation((url) => {
      if (url.includes("usage-overview")) {
        return Promise.resolve({
          data: {
            result: {
              plan: "enterprise",
              plan_display_name: "Enterprise",
              custom_contract: { status: "active" },
              billing_period_start: "2026-12-01",
              billing_period_end: "2026-12-31",
              total_with_platform: 2500,
              dimensions: [],
            },
          },
        });
      }
      if (url.includes("notifications")) {
        return Promise.resolve({ data: { result: { banners: [] } } });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    renderPage();

    const links = await screen.findByTestId("usage-plan-and-credit-links");
    expect(
      within(links).getByRole("link", { name: "Contract & credit terms" }),
    ).toHaveAttribute("href", "/dashboard/settings/billing");
  });

  // available_usd as the credit summary sends it: a JSON number with six
  // decimal places, negative when the organization owes (UsdField,
  // futureagi/agentcc/serializers/managed_credits.py).
  it.each([
    [34.99942, "AI Gateway credits: $34.99942 available"],
    [0, "AI Gateway credits: $0.00 available"],
    [-3.2, "AI Gateway credits: -$3.20 available"],
  ])("shows the AI Gateway credit balance %s", async (available, text) => {
    mockUseCentralBilling.mockReturnValue({
      isCloud: true,
      credits: { enabled: true, available_usd: available },
      wallet: { enabled: true, available_usd: available },
      creditsAvailable: true,
      creditsError: false,
      retryCredits: vi.fn(),
      creditsRetrying: false,
      isLoading: false,
    });
    mockGet.mockResolvedValue({ data: { result: { dimensions: [] } } });

    renderPage();

    const balance = await screen.findByTestId("usage-credit-balance");
    expect(balance).toHaveTextContent(text);
  });

  it("shows no credit balance when the organization has no credits", async () => {
    mockUseCentralBilling.mockReturnValue({
      isCloud: true,
      credits: null,
      wallet: null,
      creditsAvailable: false,
      creditsError: false,
      retryCredits: vi.fn(),
      creditsRetrying: false,
      isLoading: false,
    });
    mockGet.mockResolvedValue({ data: { result: { dimensions: [] } } });

    renderPage();

    await screen.findByTestId("usage-plan-and-credit-links");
    expect(screen.queryByTestId("usage-credit-balance")).toBeNull();
  });
});
