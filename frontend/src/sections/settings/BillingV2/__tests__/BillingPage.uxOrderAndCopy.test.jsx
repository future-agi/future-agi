import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import BillingPageV2 from "../BillingPage";
import BillingDetails from "../BillingDetails";
import DataRetentionSection from "../DataRetentionSection";

const mockGet = vi.fn();

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      get: (...args) => mockGet(...args),
      post: vi.fn(),
      put: vi.fn(),
      delete: vi.fn(),
    },
  };
});

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    role: "workspace_admin",
    user: { organization_role: "Owner" },
  }),
}));

vi.mock("src/utils/format-number", () => ({
  fCurrency: (val) => `$${Number(val || 0).toFixed(2)}`,
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, enqueueSnackbar: vi.fn() };
});

vi.mock("src/pages/dashboard/settings/stripeVariables", () => ({
  stripePromise: Promise.resolve(null),
}));

function renderWithQuery(ui) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("Billing page UX ordering, collapsed secondary blocks, legacy retention, and copy polish", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGet.mockImplementation((url) => {
      if (url.includes("billing-overview")) {
        return Promise.resolve({
          data: {
            result: {
              plan: "team",
              period: "2026-12",
              total: 29,
              line_items: [{ description: "Team minimum", amount: 29 }],
            },
          },
        });
      }
      if (url.includes("usage-overview")) {
        return Promise.resolve({
          data: { result: { period: "2026-12", dimensions: [] } },
        });
      }
      if (url.includes("invoices")) {
        return Promise.resolve({ data: { result: { invoices: [] } } });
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
      if (url.includes("billing-details")) {
        return Promise.resolve({
          data: {
            result: {
              name: "Acme Admin",
              company: "Acme Inc",
              email: "billing@acme.test",
            },
          },
        });
      }
      if (url.includes("retention")) {
        return Promise.resolve({
          data: {
            result: {
              plan: "team",
              included_days: 30,
              data_types: [
                { data_type: "traces", days: 30, included_days: 30 },
              ],
            },
          },
        });
      }
      if (url.includes("spend-limit")) {
        return Promise.resolve({
          data: { result: { hard_cap_usd: 87, effective_hard_cap_usd: 87 } },
        });
      }
      return Promise.reject({ response: { status: 404 } });
    });
  });

  it("places Payment Methods, Billing Details, and Invoices ahead of collapsed Cost by Workspace and Data Retention", async () => {
    renderWithQuery(<BillingPageV2 />);

    const currentPeriod = await screen.findByText("Current Period");
    const budgetsHeading = await screen.findByText("Usage budgets");
    const paymentSection = document.getElementById("billing-payment-methods");
    const detailsSection = await screen.findByTestId("billing-details");
    const invoicesHeading = document.getElementById("billing-invoices");
    const workspaceSection = await screen.findByTestId("billing-workspace-costs");
    const retentionSection = await screen.findByTestId("data-retention-section");

    const isBefore = (a, b) =>
      Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

    expect(isBefore(currentPeriod, budgetsHeading)).toBe(true);
    expect(isBefore(budgetsHeading, paymentSection)).toBe(true);
    expect(isBefore(paymentSection, detailsSection)).toBe(true);
    expect(isBefore(detailsSection, invoicesHeading)).toBe(true);
    expect(isBefore(invoicesHeading, workspaceSection)).toBe(true);
    expect(isBefore(workspaceSection, retentionSection)).toBe(true);

    // Secondary sections start collapsed and expand on click
    const wsToggle = within(workspaceSection).getByRole("button", {
      name: /Cost by workspace/i,
    });
    const drToggle = within(retentionSection).getByRole("button", {
      name: /Data retention & log storage/i,
    });
    expect(wsToggle).toHaveAttribute("aria-expanded", "false");
    expect(drToggle).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(wsToggle);
    fireEvent.click(drToggle);
    expect(wsToggle).toHaveAttribute("aria-expanded", "true");
    expect(drToggle).toHaveAttribute("aria-expanded", "true");

    // P2-2: Empty budgets renders only a single Add Budget button and crisp description
    expect(screen.getAllByRole("button", { name: /Add Budget/i })).toHaveLength(1);
    expect(screen.queryByText(/No budgets set\./)).toBeNull();
  });

  it("uses clear English in BillingDetails (P2-1)", async () => {
    renderWithQuery(<BillingDetails />);
    expect(
      await screen.findByText(/Used on your next invoices\./),
    ).toBeInTheDocument();
    expect(screen.queryByText(/They stand on your next invoices\./)).toBeNull();
  });

  it("clearly labels grandfathered 30-day retention on a Developer plan (P1-11)", async () => {
    mockGet.mockResolvedValueOnce({
      data: {
        result: {
          plan: "developer",
          included_days: 14,
          read_only: true,
          data_types: [
            { data_type: "traces", days: 30, included_days: 14 },
            { data_type: "eval_results", days: 30, included_days: 14 },
          ],
        },
      },
    });

    renderWithQuery(<DataRetentionSection plan="developer" />);
    const section = await screen.findByTestId("data-retention-section");
    expect(section).toHaveTextContent(
      "Included on Developer: 14 days · You keep 30 days from your earlier plan",
    );
    expect(screen.getByTestId("retention-row-traces")).toHaveTextContent(
      "Included (earlier plan)",
    );
  });

  const showRetention = (result) => {
    mockGet.mockResolvedValue({ data: { result } });
    renderWithQuery(<DataRetentionSection plan="team" defaultCollapsed />);
  };
  const toggle = () =>
    screen.getByRole("button", { name: /Data retention & log storage/i });

  it("opens by itself when data is going to be deleted, and still says so when closed", async () => {
    showRetention({
      plan: "team",
      included_days: 30,
      extra_retention_monthly_usd: 4.2,
      data_types: [
        {
          data_type: "traces",
          label: "Traces & spans",
          days: 90,
          included_days: 30,
          pending_change: { days: 30, effective_on: "2027-01-06" },
        },
      ],
    });
    expect(
      await screen.findByText("Shortening to 30d on Jan 6, 2027"),
    ).toBeVisible();
    expect(toggle()).toHaveAttribute("aria-expanded", "true");
    expect(
      screen.getByTestId("retention-cancel-pending-traces"),
    ).toBeInTheDocument();

    fireEvent.click(toggle());
    expect(toggle()).toHaveAttribute("aria-expanded", "false");
    const notices = screen.getByTestId("retention-closed-notices");
    expect(notices).toBeVisible();
    expect(notices).toHaveTextContent(
      "Traces & spans: shortening to 30 days on Jan 6, 2027. Older data will be deleted.",
    );
    expect(notices).toHaveTextContent(
      "Extra retention, estimated for a full month: $4.20",
    );
  });

  it("opens by itself when the retention settings could not be loaded", async () => {
    showRetention({ plan: "team", data_types: [] });
    expect(
      await screen.findByText(
        "Unable to load your current data retention settings",
      ),
    ).toBeVisible();
    expect(toggle()).toHaveAttribute("aria-expanded", "true");
  });

  it("stays closed without a notice when nothing is scheduled", async () => {
    showRetention({
      plan: "team",
      included_days: 30,
      data_types: [{ data_type: "traces", days: 30, included_days: 30 }],
    });
    await screen.findByTestId("retention-row-traces");
    expect(toggle()).toHaveAttribute("aria-expanded", "false");
    expect(
      screen.getByTestId("retention-closed-notices"),
    ).toBeEmptyDOMElement();
  });

  it.each(["team", "enterprise"])(
    "says that a contract gives the days on %s, not an earlier plan",
    async (plan) => {
      showRetention({
        plan,
        included_days: 400,
        contract_retention_days: 400,
        data_types: [{ data_type: "traces", days: 400, included_days: 400 }],
      });
      const row = await screen.findByTestId("retention-row-traces");
      expect(row).toHaveTextContent("400 days");
      expect(row).toHaveTextContent("Included in your contract");
      const section = screen.getByTestId("data-retention-section");
      expect(section).toHaveTextContent("Included in your contract: 400 days");
      expect(section).not.toHaveTextContent(/earlier plan/);
    },
  );

  it("says on the closed header that workspace costs could not be loaded", async () => {
    const answer = mockGet.getMockImplementation();
    mockGet.mockImplementation((url) =>
      url.includes("usage-overview")
        ? Promise.reject({ response: { status: 500 } })
        : answer(url),
    );
    renderWithQuery(<BillingPageV2 />);
    expect(
      await screen.findByText("Couldn't be loaded. Open to try again."),
    ).toBeVisible();
  });
});
